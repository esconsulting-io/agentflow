import {openSettingsSection} from './settings-sections';
import { expect, test, type Locator, type Page } from '@playwright/test';
import { installKnowledgeBases } from './knowledge-bases-fixture';
import { installModelAccess, openModels } from './model-access-fixture';
import { installTools } from './tools-fixture';
import { installUsers, userBudgets, userTable } from './cost-user-fixture';
import { chooseTableAction } from './table-actions';
import { installScope, scopeUrl } from './tools-scope-fixture';
import { installToolAuthoring, openAuthoringDraft } from './tool-authoring-fixture';
import { installReporting, openReport, accountTable } from './cost-reporting-fixture';

async function preview(page: Page) {
  await page.route('**/api/runtime-config', async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: 'preview', agentflow: { ...config.agentflow, enabled: false } } });
  });
}

async function expectConventions(table: Locator, identityKind: 'record' | 'model' = 'record') {
  await expect(table).toBeVisible();
  await expect(table).toHaveCSS('font-size', '14px');
  await expect(table).toHaveCSS('line-height', '20px');
  const valueBadge = table.locator(
    'tbody :is(th,td) acorn-badge[data-acorn-badge-size="sm"][data-acorn-badge-presentation="default"]:not(acorn-model-chip acorn-badge, [data-table-badge-typography="intrinsic"]):visible',
  ).first();
  if (await valueBadge.count()) {
    await expect(valueBadge).toHaveCSS('font-size', '13px');
    await expect(valueBadge).toHaveCSS('line-height', '20px');
  }
  const labels = table.locator(identityKind === 'model'
    ? 'tbody acorn-model-chip [data-acorn-badge-label]'
    : 'tbody [data-acorn-table-identity] > :last-child');
  await expect(labels.first()).toBeVisible();
  async function expectLabelsToStayOnOneLine() {
    for (const label of await labels.all()) {
      if (await label.evaluate(node => node.matches('acorn-text'))) {
        await expect(label).toHaveAttribute('max-lines', '1');
        await expect.poll(() => label.evaluate(node => {
          const text = node.querySelector('.table-record-name')!;
          return text.getBoundingClientRect().height / parseFloat(getComputedStyle(text).lineHeight);
        })).toBeCloseTo(1, 1);
        continue;
      }
      expect(await label.evaluate(node => {
        const range = document.createRange();range.selectNodeContents(node);
        return new Set([...range.getClientRects()].map(rect => rect.top)).size;
      })).toBe(1);
    }
  }
  await expectLabelsToStayOnOneLine();
  for (const icon of await table.locator('[data-acorn-table-icon]').all()) {
    expect(await icon.evaluate(node => ({ width: node.getBoundingClientRect().width, background: getComputedStyle(node).backgroundColor })))
      .toEqual({ width: 16, background: 'rgba(0, 0, 0, 0)' });
  }
  for (const button of await table.locator('tbody button').all()) {
    if (!(await button.isVisible())) continue;
    expect(await button.evaluate(node => node.hasAttribute('data-acorn-table-identity') || node.hasAttribute('data-acorn-menu-trigger') ||
      node.getAttribute('aria-haspopup') === 'dialog' && /^\+\d+ more candidates for /.test(node.getAttribute('aria-label') ?? ''))).toBe(true);
  }
  for (const badge of await table.locator('tbody acorn-badge:not(acorn-model-chip acorn-badge, [variant="choice"][overflow="wrap"])').all()) {
    if (!(await badge.isVisible())) continue;
    expect(await badge.evaluate(node => {
      const range = document.createRange();range.selectNodeContents(node);
      return new Set([...range.getClientRects()].map(rect => rect.top)).size;
    })).toBe(1);
  }
  const page = table.page(), viewport = page.viewportSize();
  for (const direction of ['ltr', 'rtl']) {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.evaluate(dir => { document.documentElement.dir = dir;document.documentElement.style.fontSize = '20px'; }, direction);
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await expectLabelsToStayOnOneLine();
  }
  if (process.env.TABLE_GUIDANCE_SCREENSHOT_DIR) {
    const label = (await table.evaluate(node => node.getAttribute('aria-label') || node.querySelector('caption')?.textContent || node.id || 'table')).replace(/[^a-z0-9]/gi, '-');
    await table.scrollIntoViewIfNeeded();
    await page.screenshot({ path: `${process.env.TABLE_GUIDANCE_SCREENSHOT_DIR}/${label}-narrow-rtl.png`, animations: 'disabled' });
  }
  await page.evaluate(() => { document.documentElement.dir = 'ltr';document.documentElement.style.fontSize = ''; });
  if (viewport) await page.setViewportSize(viewport);
  if (process.env.TABLE_GUIDANCE_SCREENSHOT_DIR) {
    const label = (await table.evaluate(node => node.getAttribute('aria-label') || node.querySelector('caption')?.textContent || node.id || 'table')).replace(/[^a-z0-9]/gi, '-');
    await table.scrollIntoViewIfNeeded();
    await page.screenshot({ path: `${process.env.TABLE_GUIDANCE_SCREENSHOT_DIR}/${label}-light.png`, animations: 'disabled' });
    await page.emulateMedia({ colorScheme: 'dark' });
    await page.evaluate(() => { document.documentElement.dataset.theme = 'dark'; });
    await page.screenshot({ path: `${process.env.TABLE_GUIDANCE_SCREENSHOT_DIR}/${label}-dark.png`, animations: 'disabled' });
    await page.evaluate(() => { document.documentElement.dataset.theme = 'light'; });
    await page.emulateMedia({ colorScheme: 'light' });
  }
}

for (const [path, label] of [
  ['/configuration/agents', 'Agents'], ['/configuration/skills', 'Skills'],
  ['/lab/experiments', 'Experiments'], ['/lab/explorer', 'Conversations'],
] as const) {
  test(`table guidance: ${label}`, async ({ page }) => {
    await preview(page);await page.goto(path);
    const table = page.getByRole('table', { name: label, exact: true });
    await expect(table.locator('tbody [data-acorn-table-identity]').first()).toBeVisible();
    await expectConventions(table);
    await page.setViewportSize({ width: 390, height: 844 });
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  });
}

test('table guidance: Knowledge Bases', async ({ page }) => {
  await installKnowledgeBases(page);await page.goto('/context/knowledge-bases');
  const table = page.getByRole('table', { name: 'Knowledge Bases', exact: true });
  await expect(table.getByRole('rowheader')).toHaveCount(4);await expectConventions(table);
});

test('table guidance: Tools and integrations', async ({ page }) => {
  await installTools(page);await page.goto('/configuration/tools');
  for (const label of ['Tools', 'Integrations', 'MCPs']) {
    if (label !== 'Tools') await page.getByRole('tab', { name: label, exact: true }).click();
    const table = page.getByRole('table', { name: label, exact: true });
    await expect(table.locator('tbody [data-acorn-table-identity]').first()).toBeVisible();await expectConventions(table);
  }
});

test('record-name tooltips appear only for rendered truncation and preserve focus on resize', async ({ page }) => {
  await installTools(page);await page.goto('/configuration/tools?section=integrations');
  const table = page.getByRole('table', { name: 'Integrations', exact: true });
  const name = table.getByRole('button', { name: 'View Google Calendar', exact: true });
  const identity = table.locator('.table-record-identity').filter({ has: page.getByRole('button', { name: 'View Google Calendar', exact: true }) });
  const tooltipContent = identity.locator('.table-record-tooltip');
  await expect(name).toBeVisible();
  await expect(table.getByRole('columnheader', { name: 'Connection test', exact: true })).toBeVisible();
  await expect(name.locator('[data-acorn-table-description]')).toHaveCount(0);
  await expect(name.locator('xpath=ancestor::*[self::th or self::td][1]').locator('[data-acorn-table-description]')).toHaveCount(0);
  await expect(table.getByRole('row').filter({ has: page.getByRole('button', { name: 'View Google Calendar', exact: true }) }).getByRole('cell').filter({ hasText: 'Calendar and event tools' })).toBeVisible();
  await name.hover();await name.focus();
  await expect(tooltipContent).toBeEmpty();await expect(page.getByRole('tooltip')).toBeHidden();
  await expect(name).not.toHaveAttribute('title');

  // Exercise the actual supplied container, independently of the table's scroll width.
  await identity.evaluate(node => { (node as HTMLElement).style.inlineSize = '5rem'; });
  await expect(tooltipContent).toContainText('Google Calendar');
  await expect(name).toBeFocused();
  await page.getByRole('searchbox', { name: 'Search integrations', exact: true }).focus();
  await name.hover();await expect(page.getByRole('tooltip')).toHaveText('Google Calendar');
  await page.getByRole('searchbox', { name: 'Search integrations', exact: true }).hover();
  await page.getByRole('searchbox', { name: 'Search integrations', exact: true }).focus();
  await expect(page.getByRole('tooltip')).toBeHidden();
  await name.focus();await expect(page.getByRole('tooltip')).toHaveText('Google Calendar');

  await identity.evaluate(node => { (node as HTMLElement).style.removeProperty('inline-size'); });
  await expect(tooltipContent).toBeEmpty();await expect(page.getByRole('tooltip')).toBeHidden();
  await expect(name).toBeFocused();
  await expect(page.locator('acorn-tooltip[data-acorn-tooltip-invalid]')).toHaveCount(0);
});

test('table guidance: Model Access', async ({ page }) => {
  const api = await installModelAccess(page);api.config.mode = 'byo';await openModels(page);
  for (const label of ['Model providers', 'External Provider Keys']) {
    const table = page.getByRole('table', { name: label, exact: true });
    await expect(table.locator('tbody [data-acorn-table-identity]').first()).toBeVisible();await expectConventions(table);
  }
});

test('table guidance: user costs and cap menu', async ({ page }) => {
  const api = await installUsers(page);await userBudgets(page);
  await expect(userTable(page).locator('tbody [data-acorn-table-identity]').first()).toBeVisible();
  await expectConventions(userTable(page));
  await page.getByRole('tab', { name: 'Breakdown', exact: true }).click();
  await page.getByRole('button', { name: 'View usage for cost-user-1', exact: true }).click();
  await expectConventions(page.getByRole('table', { name: 'User model costs', exact: true }), 'model');
  await page.getByRole('button', { name: 'Close user usage details', exact: true }).click();
  await page.getByRole('tab', { name: 'Budget', exact: true }).click();
  await chooseTableAction(page, 'Edit monthly cap for cost-user-1');
  const dialog = page.getByRole('dialog', { name: 'Monthly cap for cost-user-1', exact: true });
  await expect(dialog.getByRole('textbox')).toHaveValue('20');
  expect(api.userWrites).toHaveLength(0);
});

test('table guidance: files and content', async ({ page }) => {
  const api = await installKnowledgeBases(page);
  api.files.set('alpha', [{ filename: 'Product documentation.txt', filepath: 'docs/product.txt', document_id: 'product', file_type: '.txt', source_generation: 'generation-product', last_modified: '2026-01-02T12:00:00Z' }]);
  api.contents.set('alpha', { chunks: [{ id: 'chunk', chunk_index: 1, source_file: 'Product documentation.txt', content: 'Documentation with enough descriptive words to occupy multiple lines in a narrow table without splitting any individual words.' }], total_chunks: 1, page: 1, page_size: 20, total_pages: 1, has_next: false, has_previous: false });
  await page.goto('/context/knowledge-bases');
  await page.getByRole('button', { name: 'Open Alpha handbook', exact: true }).click();
  const panel = page.locator('acorn-drawer[open] [data-collection-detail="Knowledge base details"]');
  for (const [tab, label] of [['Files', 'Knowledge base files'], ['Content', 'Knowledge base content']]) {
    await panel.getByRole('tab', { name: tab, exact: true }).click();
    const table = panel.getByRole('table', { name: label, exact: true });
    await expect(table.locator('[data-acorn-table-identity]').first()).toBeVisible();
    await expectConventions(table);
  }
});

test('table guidance: scoped resources', async ({ page }) => {
  await installScope(page, { override: true });await page.goto(scopeUrl);await openSettingsSection(page,/^Availability at/);
  const table = page.getByRole('table', { name: 'Scoped resources', exact: true });
  await expect(table.locator('[data-acorn-table-identity]').first()).toBeVisible();await expectConventions(table);
});

test('table guidance: saved integration references', async ({ page }) => {
  await installToolAuthoring(page);await page.goto('/configuration/tools');await openAuthoringDraft(page);
  const table = page.getByRole('table', { name: 'Saved integration references', exact: true });
  await expect(table.locator('[data-acorn-table-identity]').first()).toBeVisible();await expectConventions(table);
});

test('table guidance: account costs', async ({ page }) => {
  await installReporting(page);await openReport(page);await expectConventions(accountTable(page));
});
