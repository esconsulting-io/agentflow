import { expect, test } from '@playwright/test';
import { mentionDeferred, mentionQuery, mentionTable } from './mentions-fixture';
import { installMentionDetails, mentionPanel, openMention } from './mentions-mn02-fixture';
import { clickSettledClose } from './drawer-actions';

test('local/mention.detail.open', async ({ page }) => {
  const api = await installMentionDetails(page); await page.goto('/configuration/mentions');
  await openMention(page);
  await expect(mentionPanel(page)).toBeVisible();
  await expect(mentionPanel(page).getByRole('heading', { name: 'Priority', exact: true })).toBeFocused();
  expect(api.calls.filter(c => c.view === 'detail').map(c => [c.id, c.includeSourceConfig])).toEqual([['mt-priority-A', 'true']]);
  await clickSettledClose(mentionPanel(page).getByRole('button', { name: 'Close mention details', exact: true }));
  const launcher = page.getByRole('button', { name: 'View Priority details', exact: true });
  for (const key of ['Enter', 'Space']) {
    await launcher.press(key); await expect(mentionPanel(page)).toBeVisible();
    await clickSettledClose(mentionPanel(page).getByRole('button', { name: 'Close mention details', exact: true }));
    await expect(mentionPanel(page)).toHaveCount(0);
  }
  const accountRow = mentionTable(page).getByRole('row', { name: /View Account details/ });
  await accountRow.press('Enter'); await expect(mentionPanel(page).getByRole('heading', { name: 'Account', exact: true })).toBeVisible();
  await clickSettledClose(mentionPanel(page).getByRole('button', { name: 'Close mention details', exact: true }));
  await expect(mentionPanel(page)).toHaveCount(0);
  await accountRow.getByRole('cell').first().click(); await expect(mentionPanel(page)).toBeVisible();
  await clickSettledClose(mentionPanel(page).getByRole('button', { name: 'Close mention details', exact: true }));
  await expect(accountRow).toBeFocused();
  expect(api.calls.every(c => c.method === 'GET')).toBe(true);
});

test('local/mention.detail.loading', async ({ page }) => {
  const api = await installMentionDetails(page), waiting = mentionDeferred();
  api.beforeDetail = () => waiting.promise;
  try {
    await page.goto('/configuration/mentions'); await openMention(page);
    await expect(mentionPanel(page).getByRole('status')).toContainText('Loading mention details…');
    await expect(page.locator('table')).toBeAttached();
    await expect(mentionPanel(page).getByRole('button', { name: 'Edit', exact: true })).toHaveCount(0);
  } finally { waiting.resolve(); }
  await expect(mentionPanel(page)).toContainText('Saved definition for Priority.');
});

test('mention search opens beside the complete drawer and returns to its launcher', async ({ page }) => {
  const api = await installMentionDetails(page);
  Object.assign(api.data.host, { canSearch: true });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/configuration/mentions');
  await openMention(page);
  const detail = mentionPanel(page);
  const launcher = detail.getByRole('button', { name: 'Open mention search test', exact: true });
  const layout = detail.locator('acorn-split-layout.drawer-pane-layout');
  const initialWidth = (await layout.boundingBox())!.width;
  await launcher.press('Enter');
  const sibling = layout.locator('acorn-panel[label="Mention test"]');
  await expect(sibling.getByRole('heading', { name: 'Mention test', exact: true })).toBeFocused();
  await expect(layout).toHaveAttribute('view', 'split');
  expect((await layout.boundingBox())!.width).toBeCloseTo(initialWidth);
  expect(Math.abs((await sibling.boundingBox())!.y - (await detail.boundingBox())!.y)).toBeLessThan(2);
  await sibling.getByRole('searchbox', { name: 'Search mention options' }).fill('High');
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(layout).toHaveAttribute('view', 'companion');
  await expect(detail.locator('.drawer-primary-pane')).toBeHidden();
  await expect(sibling.getByRole('searchbox', { name: 'Search mention options' })).toHaveValue('High');
  await expect(sibling.getByRole('searchbox', { name: 'Search mention options' })).toBeFocused();
  await sibling.getByRole('button', { name: 'Back to details', exact: true }).click();
  await expect(launcher).toBeFocused();
});

test('local/mention.detail.load', async ({ page }) => {
  const api = await installMentionDetails(page); await page.goto('/configuration/mentions'); await openMention(page);
  await expect(mentionPanel(page).getByRole('definition')).toHaveText(['Saved definition for Priority.', '@', 'Enabled', 'User', 'Manual choices', 'Static options', 'Default', 'No drawer', 'Provider fields']);
  await clickSettledClose(mentionPanel(page).getByRole('button', { name: 'Close mention details', exact: true }));
  await openMention(page, 'Account');
  await expect(mentionPanel(page)).toContainText('System');
  await expect(mentionPanel(page)).toContainText('Customer records resolver');
  expect(api.calls.filter(c => c.view === 'detail').at(-1)?.includeSourceConfig).toBe('false');
  await expect(mentionPanel(page).getByRole('button', { name: 'Edit', exact: true })).toHaveCount(0);
});

test('local/mention.detail.error', async ({ page }) => {
  const api = await installMentionDetails(page); api.detailFailure.set('mt-priority-A', 503);
  await page.goto('/configuration/mentions'); await openMention(page);
  await expect(mentionPanel(page).getByRole('alert')).toContainText('Couldn’t load mention details.');
  await expect(mentionPanel(page).getByRole('button', { name: 'Try again', exact: true })).toBeVisible();
  await expect(mentionPanel(page)).not.toContainText('Choose the urgency of a support case.');
});

test('local/mention.detail.retry', async ({ page }) => {
  const api = await installMentionDetails(page); api.detailFailure.set('mt-priority-A', 503);
  await page.goto('/configuration/mentions'); await openMention(page);
  const retry = mentionPanel(page).getByRole('button', { name: 'Try again', exact: true });
  await expect(retry).toBeVisible();
  api.detailFailure.clear(); api.detailMalformed.add('mt-priority-A'); await retry.click();
  await expect(mentionPanel(page).getByRole('alert')).toBeVisible();
  api.detailMalformed.clear(); api.details['mt-priority-A'].description = 'Authoritative saved definition.'; await retry.click();
  await expect(mentionPanel(page)).toContainText('Authoritative saved definition.');
  expect(api.calls.filter(c => c.view === 'detail').every(c => c.id === 'mt-priority-A')).toBe(true);
});

test('local/mention.detail.transient-read-failure-retries-before-alert', async ({ page }) => {
  const api = await installMentionDetails(page), attempts = new Map<string, number>();
  api.beforeDetail = async id => {
    const count = (attempts.get(id) ?? 0) + 1;
    attempts.set(id, count);
    if (count === 1) api.detailFailure.set(id, 503);
    else api.detailFailure.delete(id);
  };
  await page.goto('/configuration/mentions'); await page.bringToFront(); await openMention(page, 'Priority');
  await expect(mentionPanel(page)).toContainText('Saved definition for Priority.');
  await expect(mentionPanel(page).getByRole('alert')).toHaveCount(0);
  expect(attempts.get('mt-priority-A')).toBe(2);
});

test('local/mention.detail.switch', async ({ page }) => {
  await installMentionDetails(page); await page.goto('/configuration/mentions');
  await mentionQuery(page).fill('crm');
  await mentionTable(page).getByRole('button', { name: 'Name', exact: true }).click();
  await openMention(page, 'Account'); await expect(mentionPanel(page)).toContainText('Saved definition for Account.');
  await openMention(page, 'Support case'); await expect(mentionPanel(page)).toContainText('Saved definition for Support case.');
  await clickSettledClose(mentionPanel(page).getByRole('button', { name: 'Close mention details', exact: true }));
  await expect(mentionQuery(page)).toHaveValue('crm');
  await expect(mentionTable(page).locator('[data-acorn-table-identity]')).toHaveText(['Support case', 'Account']);
});

test('local/mention.detail.close', async ({ page }) => {
  await installMentionDetails(page); await page.goto('/configuration/mentions');
  await mentionQuery(page).fill('priority'); await openMention(page);
  await clickSettledClose(mentionPanel(page).getByRole('button', { name: 'Close mention details', exact: true }));
  await expect(mentionPanel(page)).toHaveCount(0);
  await expect(mentionQuery(page)).toHaveValue('priority'); await expect(mentionTable(page).locator('[data-acorn-table-identity]')).toHaveText(['Priority']);
  await openMention(page); await expect(mentionPanel(page).getByRole('heading', { name: 'Priority', exact: true })).toBeFocused(); await page.keyboard.press('Escape'); await expect(mentionPanel(page)).toHaveCount(0);
});

test('local/mention.preview.inspect', async ({ page }) => {
  const api = await installMentionDetails(page), type = api.details['mt-priority-A'];
  type.label = 'Priority <script>bad()</script>'; type.display_config = { hover_preview: {
    title: 'Saved <em>example</em>', source_name: 'Preview source', description: 'Illustrative context.', secondary_meta: 'Example only',
    detail_rows: [{ label: 'Owner', value: 'Dana Lee' }], badges: [{ label: 'Ready', tone: 'success' }], icon_url: '/fixture-icon.svg',
  } };
  await page.route('**/fixture-icon.svg', route => route.fulfill({ contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16"><rect width="16" height="16"/></svg>' }));
  await page.goto('/configuration/mentions'); await openMention(page);
  const preview = mentionPanel(page).getByRole('region', { name: 'Mention preview', exact: true });
  const citation = page.getByRole('button', { name: 'Saved <em>example</em>', exact: true });
  const sourcePreview = page.locator('[data-acorn-source-preview]');
  await expect(citation).toBeVisible();
  await citation.hover(); await expect(sourcePreview).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Saved <em>example</em>', exact: true })).toBeVisible();
  await expect(mentionPanel(page).locator('script')).toHaveCount(0);
  await expect(page.getByText('Preview source', { exact: true })).toBeVisible();
  await expect(page.getByText('Illustrative context.', { exact: true })).toBeVisible();
  await expect(page.getByText('Owner', { exact: true })).toBeVisible(); await expect(page.getByText('Dana Lee', { exact: true })).toBeVisible();
  await expect(page.getByText('Ready', { exact: true })).toBeVisible();
  await page.mouse.move(0, 0); await citation.focus();
  await expect(citation).toBeFocused(); await expect(sourcePreview).toBeVisible();
  await citation.click(); await expect(sourcePreview).toBeHidden();
});

test('local/mention.preview.long-display-content stays within a narrow viewport', async ({ page }) => {
  const api = await installMentionDetails(page);
  const title = 'Northwestern Memorial Health System enterprise renewal and clinical integration partnership';
  api.details['mt-account-A'].display_config = { hover_preview: {
    title,
    source_name: 'Salesforce Health Cloud account records',
    description: 'A multi-region healthcare partnership coordinating a phased clinical data integration, procurement review, and renewal plan across several care delivery teams.',
    secondary_meta: 'Primary contact: aleksandra.wisniewska-kowalczyk@northwestern-memorial-health.example',
    detail_rows: [
      { label: 'Annual recurring revenue', value: '$12,450,000' },
      { label: 'Primary implementation and customer-success owner', value: 'Aleksandra Wiśniewska-Kowalczyk' },
      { label: 'Account health', value: 'Stable after a delayed integration rollout' },
    ],
    badges: [{ label: 'Customer success and enterprise expansion', tone: 'success' }],
  } };
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/configuration/mentions'); await openMention(page, 'Account');
  const citation = page.getByRole('button', { name: title, exact: true });
  const sourcePreview = page.locator('[data-acorn-source-preview]');
  await citation.hover(); await expect(sourcePreview).toBeVisible();
  await expect(sourcePreview).toContainText('Aleksandra Wiśniewska-Kowalczyk');
  const bounds = await sourcePreview.evaluate(element => {
    const rect = element.getBoundingClientRect();
    return { left: rect.left, right: rect.right, viewportWidth: innerWidth, scrollWidth: document.documentElement.scrollWidth };
  });
  expect(bounds.left).toBeGreaterThanOrEqual(0);
  expect(bounds.right).toBeLessThanOrEqual(bounds.viewportWidth);
  expect(bounds.scrollWidth).toBeLessThanOrEqual(bounds.viewportWidth);
});

test('local/mention.preview.link', async ({ page }) => {
  const api = await installMentionDetails(page);
  api.details['mt-priority-A'].display_config = { hover_preview: { title: 'Research example', target_url: 'https://example.com/research' } };
  await page.context().route('https://example.com/research', route => route.fulfill({ body: 'Fictitious preview destination' }));
  await page.goto('/configuration/mentions'); await openMention(page);
  const citation = page.getByRole('link', { name: 'Research example (new tab)', exact: true });
  await expect(citation).toBeVisible(); await expect(citation).toHaveAttribute('href', 'https://example.com/research');
  const opened = page.waitForEvent('popup'); await citation.click(); const popup = await opened;
  await expect(popup).toHaveURL('https://example.com/research'); await popup.close();
  await expect(mentionPanel(page)).toBeVisible();
});

test('local/mention.detail.advanced.open', async ({ page }) => {
  await installMentionDetails(page); await page.goto('/configuration/mentions'); await openMention(page, 'Support case');
  const advanced = mentionPanel(page).locator('acorn-disclosure[label="Provider configuration"]');
  await expect(advanced.getByText('The saved object.', { exact: true })).toBeHidden();
  await advanced.locator('summary').click();
  await expect(advanced).toContainText('cases'); await expect(advanced).toContainText('{"active":true}');
  await expect(advanced).toContainText('Required'); await expect(advanced).toContainText('Not set');
  await expect(advanced.getByRole('textbox')).toHaveCount(0);
});

test('local/mention.detail.advanced.close', async ({ page }) => {
  await installMentionDetails(page); await page.goto('/configuration/mentions'); await openMention(page, 'Support case');
  const advanced = mentionPanel(page).locator('acorn-disclosure[label="Provider configuration"]');
  await advanced.locator('summary').click(); await expect(advanced.getByText('The saved object.', { exact: true })).toBeVisible();
  await advanced.locator('summary').click(); await expect(advanced.getByText('The saved object.', { exact: true })).toBeHidden();
  await expect(mentionPanel(page)).toContainText('Saved definition for Support case.');
});

test('local/mention.detail.identity', async ({ page }) => {
  const api = await installMentionDetails(page), waiting = mentionDeferred();
  api.beforeDetail = id => id === 'mt-priority-A' ? waiting.promise : Promise.resolve();
  try {
    await page.goto('/configuration/mentions'); await openMention(page);
    await expect(mentionPanel(page).getByRole('status')).toBeVisible();
    await openMention(page, 'Support case');
    await expect(mentionPanel(page)).toContainText('Saved definition for Support case.');
    waiting.resolve(); await expect(mentionPanel(page)).not.toContainText('Saved definition for Priority.');
    await expect(mentionPanel(page).getByRole('heading', { name: 'Support case', exact: true })).toBeVisible();
  } finally { waiting.resolve(); }
  const reloading = mentionDeferred();
  api.beforeDetail = id => id === 'mt-priority-A' ? reloading.promise : Promise.resolve();
  try {
    await openMention(page);
    await expect(mentionPanel(page).getByRole('status')).toContainText('Loading mention details…');
    await expect(mentionPanel(page)).not.toContainText('Saved definition for Support case.');
    await expect(mentionPanel(page).getByRole('button', { name: 'Edit', exact: true })).toHaveCount(0);
  } finally { reloading.resolve(); }
  await expect(mentionPanel(page)).toContainText('Saved definition for Priority.');
  api.details['mt-account-A'].id = 'mt-priority-A';
  await openMention(page, 'Account'); await expect(mentionPanel(page).getByRole('alert')).toBeVisible();
  await expect(mentionPanel(page).getByRole('button', { name: 'Edit', exact: true })).toHaveCount(0);
});

test('local/mention.detail.return-focus', async ({ page }) => {
  await installMentionDetails(page); await page.goto('/configuration/mentions'); await openMention(page);
  await openMention(page, 'Support case');
  await clickSettledClose(mentionPanel(page).getByRole('button', { name: 'Close mention details', exact: true }));
  await expect(mentionPanel(page)).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'View Support case details', exact: true })).toBeFocused();
  await openMention(page); await clickSettledClose(mentionPanel(page).getByRole('button', { name: 'Close mention details', exact: true }));
  await expect(mentionQuery(page)).toBeVisible();
});
