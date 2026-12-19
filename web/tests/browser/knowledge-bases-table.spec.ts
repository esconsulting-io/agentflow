import { viewportWidths } from './viewport-lanes';
import { expect, test } from '@playwright/test';
import { installKnowledgeBases } from './knowledge-bases-fixture';

test('knowledge base names and statuses stay readable as their container narrows', { tag: '@viewport-matrix' }, async ({ page }) => {
  const api = await installKnowledgeBases(page);
  const name = 'International customer onboarding policies and operating procedures';
  api.records[0]!.name = name;
  api.details.get('alpha')!.name = name;
  api.records[3]!.name = 'Unbroken'.repeat(20);
  await page.setViewportSize({ width: 2400, height: 900 });
  await page.goto('/context/knowledge-bases');
  const table = page.getByRole('table', { name: 'Knowledge Bases', exact: true });
  await expect(table.getByRole('rowheader')).toHaveCount(4);
  expect((await table.boundingBox())!.width).toBeGreaterThan(300);
  const longName = table.getByRole('button', { name: `Open ${api.records[3]!.name}`, exact: true });
  await expect.poll(async () => (await longName.boundingBox())!.width).toBeCloseTo(300, 0);
  for (const width of viewportWidths([1600, 1280, 854, 390, 320])) {
    await page.setViewportSize({ width, height: 900 });
    const title = table.getByRole('button', { name: `Open ${name}`, exact: true }).locator('span').last();
    await expect.poll(() => title.evaluate(element => {
      const range = document.createRange();range.selectNodeContents(element);
      return new Set([...range.getClientRects()].map(rect => rect.top)).size;
    })).toBe(1);
    for (const badge of await table.locator('acorn-badge').all()) {
      expect(await badge.evaluate(element => {
        const range = document.createRange();range.selectNodeContents(element);
        return new Set([...range.getClientRects()].map(rect => rect.top)).size;
      })).toBe(1);
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    const heights = await table.locator('tbody tr').evaluateAll(rows => rows.map(row => {
      const cell = row.querySelector<HTMLElement>('th:not([hidden]), td:not([hidden])')!;
      const style = getComputedStyle(cell);
      return cell.getBoundingClientRect().height - parseFloat(style.borderTopWidth) - parseFloat(style.borderBottomWidth);
    }));
    expect(Math.max(...heights) - Math.min(...heights)).toBeLessThanOrEqual(1);
    const actions = table.getByRole('button', { name: `Actions for ${name}`, exact: true });
    await actions.scrollIntoViewIfNeeded();await expect(actions).toBeInViewport();
    if (process.env.KB_TABLE_SCREENSHOT_DIR) await page.screenshot({ path: `${process.env.KB_TABLE_SCREENSHOT_DIR}/table-${width}.png` });
  }
  await longName.focus();
  await expect(page.getByRole('tooltip')).toContainText(api.records[3]!.name);
  expect(await page.getByRole('tooltip').evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true);
  await page.keyboard.press('Escape');
  await table.getByRole('button', { name: `Open ${name}`, exact: true }).focus();
  await expect(page.getByRole('tooltip')).toContainText(name);
  await page.keyboard.press('Escape');
  await page.keyboard.press('Enter');
  await expect(page.getByRole('heading', { name, exact: true })).toBeVisible();
});

test('row menus explain unavailable actions and restore keyboard focus', async ({ page }) => {
  await installKnowledgeBases(page);
  await page.goto('/context/knowledge-bases');
  const actions = page.getByRole('button', { name: 'Actions for Alpha handbook', exact: true });
  await actions.focus();await page.keyboard.press('Enter');
  const menu = page.getByRole('menu', { name: 'Actions for Alpha handbook', exact: true });
  await expect(menu).toBeVisible();
  await expect(menu.getByRole('menuitem', { name: 'Reindex', exact: true })).toBeDisabled();
  await expect(menu.getByRole('menuitem', { name: 'Delete', exact: true })).toBeDisabled();
  await expect(menu).toContainText('Refresh is unavailable in this workspace.');
  await expect(menu).toContainText('Deletion is unavailable in this workspace.');
  await expect(page.locator('acorn-drawer[open] [data-collection-detail="Knowledge base details"]')).toHaveCount(0);
  await page.keyboard.press('Escape');await expect(actions).toBeFocused();
  await expect(menu).toBeHidden();
});

test('multiline descriptions keep the compact icon inline with the first name line', async ({ page }) => {
  const api = await installKnowledgeBases(page);
  api.records[0]!.description = 'Policies and operating procedures for customer onboarding and ongoing support.';
  await page.setViewportSize({ width: 2400, height: 1000 });
  await page.goto('/context/knowledge-bases');
  const table = page.getByRole('table', { name: 'Knowledge Bases', exact: true });
  const row = table.getByRole('row').filter({ has: page.getByRole('button', { name: 'Open Alpha handbook', exact: true }) });
  const geometry = () => row.evaluate(element => {
    const name = element.querySelector('.table-record-name')!;
    const description = element.querySelector<HTMLElement>('[data-acorn-table-description]')!;
    const firstLine = (node: Element) => {
      const range = document.createRange();range.selectNodeContents(node);
      return range.getClientRects()[0]!.top;
    };
    const center = (node: Element) => { const rect = node.getBoundingClientRect();return rect.top + rect.height / 2; };
    const rowCenter = center(element);
    const icon = element.querySelector('[data-acorn-table-icon]')!;
    const centered = [...element.querySelectorAll('.kb-group, td time, td acorn-badge, td [data-acorn-menu-trigger]')];
    return {
      nameOffset: Math.abs(firstLine(name) - firstLine(description)),
      iconOffset: Math.abs(center(icon) - center(name)),
      iconSize: icon.getBoundingClientRect().width,
      lines: description.offsetHeight / Number.parseFloat(getComputedStyle(description).lineHeight),
      centerOffsets: centered.map(node => Math.abs(center(node) - rowCenter)),
    };
  });
  await expect.poll(async () => (await geometry()).lines).toBe(2);
  await expect.poll(async () => (await geometry()).nameOffset).toBeLessThanOrEqual(1);
  expect((await geometry()).iconOffset).toBeLessThanOrEqual(1);
  expect((await geometry()).iconSize).toBe(16);
  expect((await geometry()).centerOffsets.every(offset => offset <= 1)).toBe(true);
  if (process.env.KB_TABLE_SCREENSHOT_DIR) await table.screenshot({ path: `${process.env.KB_TABLE_SCREENSHOT_DIR}/table-multiline.png` });

  await page.setViewportSize({ width: 1280, height: 900 });
  await expect(row.locator('[data-acorn-table-description]')).toBeHidden();
  await expect.poll(() => row.evaluate(element => {
    const label = element.querySelector('.table-record-name')!, name = label.getBoundingClientRect();
    const cell = label.closest('th')!, rect = cell.getBoundingClientRect(), style = getComputedStyle(cell);
    const contentTop = rect.top + parseFloat(style.borderTopWidth), contentBottom = rect.bottom - parseFloat(style.borderBottomWidth);
    return Math.abs(name.top + name.height / 2 - (contentTop + contentBottom) / 2);
  })).toBeLessThanOrEqual(1);

  api.records[0]!.description = 'Short description';
  await page.setViewportSize({ width: 2400, height: 1000 });await page.reload();
  await expect(row.locator('[data-acorn-table-description]')).toHaveText('Short description');
  await expect.poll(async () => (await geometry()).lines).toBe(1);
  await expect.poll(async () => (await geometry()).nameOffset).toBeLessThanOrEqual(1);
});
