import { startupStatus } from "./startup-status";
import { responsiveCoverage } from './viewport-lanes';
import { expect, test } from '@playwright/test';
import { installSkills } from '../fixtures/skills/sp01';

test.use({ viewport: { width: 1920, height: 1000 } });

const table = (page: import('@playwright/test').Page) => page.getByRole('table', { name: 'Skills', exact: true });
const search = (page: import('@playwright/test').Page) => page.getByRole('searchbox', { name: 'Search skills', exact: true });
const names = (page: import('@playwright/test').Page) => table(page).locator('tbody [data-acorn-table-identity]');

async function expectResultRowLayout(page: import('@playwright/test').Page) {
  const result = table(page).locator('[data-acorn-data-table-state] > div');
  const expectCentered = async () => {
    await expect.poll(() => result.evaluate(content => {
      const port = content.closest('acorn-table')!;
      const viewport = port.getBoundingClientRect(), bounds = content.getBoundingClientRect();
      // clientLeft includes a leading RTL scrollbar; clientWidth excludes its gutter.
      const center = viewport.left + port.clientLeft + port.clientWidth / 2;
      return Math.abs((bounds.left + bounds.right) / 2 - center);
    }), 'result content stays centered in the visible table viewport').toBeLessThanOrEqual(1);
  };
  await expect(table(page).getByRole('columnheader')).toHaveText(['Name', 'Description', 'Source', 'Tags', 'Availability', 'Created in']);
  await expect.poll(() => table(page).evaluate(element => {
    const port = element.closest('acorn-table')!;
    return port.scrollWidth - port.clientWidth;
  }), 'the result row must not create desktop overflow').toBeLessThanOrEqual(1);
  await expectCentered();
  for (const direction of ['ltr', 'rtl'] as const) {
    await page.setViewportSize({ width: 320, height: 844 });
    await page.evaluate(dir => {
      document.documentElement.dir = dir;
      document.documentElement.style.fontSize = dir === 'rtl' ? '20px' : '';
    }, direction);
    // The primary columns may scroll, but result content follows the visible region.
    await expect.poll(() => table(page).evaluate(element => {
      const port = element.closest('acorn-table')!;
      return port.scrollWidth > port.clientWidth;
    })).toBe(true);
    await expectCentered();
    await table(page).evaluate((element, dir) => {
      element.closest('acorn-table')!.scrollLeft = dir === 'rtl' ? -10000 : 10000;
    }, direction);
    await expectCentered();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  }
}

test('local/skill.catalog.open', async ({ page }) => {
  const api = await installSkills(page);
  await page.goto('/configuration/skills');
  await expect(names(page)).toHaveText(['appointment-scheduling', 'meeting-notes', 'system-planning']);
  await expect(table(page).getByRole('columnheader')).toHaveText(['Name', 'Description', 'Source', 'Tags', 'Availability', 'Created in']);
  await expect(table(page).getByRole('button', { name: 'meeting-notes availability, Off', exact: true })).toBeVisible();
  expect(api.writes).toEqual([]);
});

test('local/skill.catalog.loading', async ({ page }) => {
  const api = await installSkills(page);
  const pending = Promise.withResolvers<void>();
  api.beforeRead = () => pending.promise;
  await page.goto('/configuration/skills');
  await expect(startupStatus(page)).toBeVisible();
  await expect(search(page)).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Create', exact: true })).toHaveCount(0);
  pending.resolve();
  await expect(names(page)).toHaveCount(3);
});

test('local/skill.catalog.empty', async ({ page }) => {
  const api = await installSkills(page); api.records = [];
  await page.goto('/configuration/skills');
  await expect(page.getByRole('heading', { name: 'No skills yet', exact: true })).toBeVisible();
  await expect(page.getByRole('alert')).toHaveCount(0);
  await expectResultRowLayout(page);
});

test('local/skill.catalog.error', async ({ page }) => {
  const api = await installSkills(page); api.failures = 1;
  await page.goto('/configuration/skills');
  await expect(page.getByRole('alert')).toContainText('Couldn’t load skills.');
  await expect(page.getByRole('button', { name: 'Retry loading', exact: true })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'No skills yet', exact: true })).toHaveCount(0);
  await expectResultRowLayout(page);
});

test('local/skill.catalog.retry', async ({ page }) => {
  const api = await installSkills(page); api.failures = 2;
  await page.goto('/configuration/skills');
  await expect(page.getByRole('alert')).toBeVisible();
  await page.getByRole('button', { name: 'Retry loading', exact: true }).click();
  await expect.poll(() => api.reads.length).toBe(2);
  await expect(page.getByRole('alert')).toBeVisible();
  await page.getByRole('button', { name: 'Retry loading', exact: true }).click();
  await expect(names(page)).toHaveCount(3);
  expect(api.reads.map(url => url.pathname)).toEqual(Array(3).fill('/demo/catalogs/skills.json'));
  expect(api.writes).toEqual([]);
});

test('local/skill.catalog.search', async ({ page }) => {
  const api = await installSkills(page);
  await page.goto('/configuration/skills');
  for (const [query, expected] of [
    ['  APPOINTMENT  ', ['appointment-scheduling']],
    ['summarize', ['meeting-notes']],
    ['system', ['system-planning']],
    ['PRODUCTIVITY', ['meeting-notes']],
    ['  MainAgent ', ['appointment-scheduling']],
  ] as const) {
    await search(page).fill(query);
    await expect(names(page)).toHaveText([...expected]);
  }
  expect(api.writes).toEqual([]);
});

test('local/skill.catalog.no-match', async ({ page }) => {
  await installSkills(page); await page.goto('/configuration/skills');
  await search(page).fill('zzz-no-skill');
  await expect(page.getByRole('heading', { name: 'No matching skills', exact: true })).toBeVisible();
  await expect(page.getByText('Try a different search or clear it.', { exact: true })).toBeVisible();
  await expect(search(page)).toHaveValue('zzz-no-skill');
  await expectResultRowLayout(page);
  await page.getByRole('button', { name: 'Clear search', exact: true }).click();
  await expect(names(page)).toHaveCount(3);
  await page.setViewportSize({ width: 1920, height: 1000 });
  await page.evaluate(() => { document.documentElement.dir = 'ltr'; document.documentElement.style.fontSize = ''; });
  await expect(table(page).getByRole('columnheader')).toHaveText(['Name', 'Description', 'Source', 'Tags', 'Availability', 'Created in']);
});

test('local/skill.catalog.clear', async ({ page }) => {
  const api = await installSkills(page); await page.goto('/configuration/skills');
  await search(page).fill('zzz-no-skill');
  await page.getByRole('button', { name: 'Clear search', exact: true }).click();
  await expect(search(page)).toHaveValue('');
  await expect(search(page)).toBeFocused();
  await expect(names(page)).toHaveCount(3);
  expect(api.writes).toEqual([]);
});

test('local/skill.catalog.sort', async ({ page }) => {
  await installSkills(page); await page.goto('/configuration/skills');
  const name = table(page).getByRole('columnheader', { name: 'Name', exact: true });
  await name.getByRole('button').click(); await expect(name).toHaveAttribute('aria-sort', 'descending');
  await expect(names(page)).toHaveText(['system-planning', 'meeting-notes', 'appointment-scheduling']);
  await name.getByRole('button').click(); await expect(name).not.toHaveAttribute('aria-sort');
  await expect(names(page)).toHaveText(['appointment-scheduling', 'meeting-notes', 'system-planning']);
  const description = table(page).getByRole('columnheader', { name: 'Description', exact: true });
  await description.getByRole('button').click(); await expect(description).toHaveAttribute('aria-sort', 'ascending');
  await expect(names(page)).toHaveText(['system-planning', 'appointment-scheduling', 'meeting-notes']);
  const source = table(page).getByRole('columnheader', { name: 'Source', exact: true });
  await source.getByRole('button').click(); await expect(source).toHaveAttribute('aria-sort', 'ascending');
  await expect(names(page).first()).toHaveText('system-planning');
  await page.setViewportSize({ width: 390, height: 844 });
  await source.scrollIntoViewIfNeeded();
  await expect(source).toBeInViewport();
  await expect(source).toHaveAttribute('aria-sort', 'ascending');
});

test('local/skill.catalog.standalone-columns', async ({ page }) => {
  await installSkills(page); await page.goto('/configuration/skills');
  await expect(table(page).getByRole('columnheader', { name: 'Tags', exact: true })).toBeVisible();
  const available = table(page).getByRole('columnheader', { name: 'Availability', exact: true });
  await available.getByRole('button').click();
  await expect(available).toHaveAttribute('aria-sort', 'ascending');
  await expect(names(page).first()).toHaveText('meeting-notes');
});

test('local/skill.catalog.actions', async ({ page }) => {
  const api = await installSkills(page); await page.goto('/configuration/skills');
  const create = page.getByRole('button', { name: 'Create', exact: true });
  await expect(create).toBeEnabled();
  await create.focus(); await page.keyboard.press('Enter');
  const menu = page.getByRole('menu', { name: 'Create skill', exact: true });
  await expect(menu.getByRole('menuitem')).toHaveText(['Create via chat', 'Upload skill']);
  await page.keyboard.press('Escape'); await expect(create).toBeFocused();
  await expect(menu).toBeHidden();
  expect(api.writes).toEqual([]);
});

test('SP01 keeps availability visible and full skill names accessible as the container narrows', { tag: '@viewport-matrix' }, async ({ page }) => {
  const api = await installSkills(page);
  api.records[2].name = 'International customer appointment scheduling and coordination';
  api.records[2].description = 'Plan appointments across offices, teams and time zones while keeping the complete skill identity available.';
  await page.goto('/configuration/skills');
  await expect(names(page)).toHaveCount(3);
  const create = page.getByRole('button', { name: 'Create', exact: true });
  await create.click();
  const menu = page.getByRole('menu', { name: 'Create skill', exact: true });
  await expect(menu).toBeVisible();
  const provenance = table(page).getByRole('cell', { name: 'Tenant', exact: true }).first();
  await provenance.scrollIntoViewIfNeeded();
  expect(await provenance.evaluate(cell => {
    const range = document.createRange(); range.selectNodeContents(cell);
    const text = range.getBoundingClientRect(), viewport = cell.closest('acorn-table')!.getBoundingClientRect();
    return text.left >= viewport.left && text.right <= viewport.right;
  })).toBe(true);
  await page.keyboard.press('Escape');
  await expect(create).toBeFocused();
  const shortName = page.getByRole('button', { name: 'Open meeting-notes', exact: true });
  await shortName.focus();
  await expect(page.getByRole('tooltip')).toHaveCount(0);
  const longName = page.getByRole('button', { name: `Open ${api.records[2]!.name}`, exact: true });
  await expect.poll(async () => (await longName.boundingBox())!.width).toBeLessThanOrEqual(300);
  await longName.focus();
  await expect(page.getByRole('tooltip')).toContainText(api.records[2]!.name);
  await page.keyboard.press('Escape');
  await page.setViewportSize({ width: 1280, height: 900 });
  await expect(table(page).getByRole('columnheader', { name: 'Description', exact: true })).toBeHidden();
  for (const control of await table(page).getByRole('button',{name:/ availability,/}).all()) await expect(control).toBeInViewport();
  await expect.poll(() => table(page).evaluate(element => {
    const viewport = element.closest('acorn-table')!;
    return viewport.scrollWidth <= viewport.clientWidth;
  })).toBe(true);
  if (responsiveCoverage()) {
    await page.setViewportSize({ width: 390, height: 844 });
    await table(page).evaluate(element => { element.closest('acorn-table')!.scrollLeft = 0; });
    await create.click();
    await expect(menu).toBeVisible();
    await expect(menu.getByRole('menuitem', { name: 'Upload skill', exact: true })).toBeVisible();
    await expect(menu).toBeFocused();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.keyboard.press('Escape');
    await expect(create).toBeFocused();
    await longName.focus();
    await expect(page.getByRole('tooltip')).toContainText(api.records[2]!.name);
    await page.keyboard.press('Escape');
    await page.setViewportSize({ width: 320, height: 844 });
    await expect.poll(() => table(page).evaluate(element => {
      const viewport = element.closest('acorn-table')!;
      return viewport.scrollWidth > viewport.clientWidth;
    })).toBe(true);
    const unavailable = table(page).getByRole('button', { name: 'meeting-notes availability, Off', exact: true });
    await unavailable.scrollIntoViewIfNeeded();
    await expect(unavailable).toBeInViewport();
    await page.evaluate(() => { document.documentElement.dir = 'rtl';document.documentElement.style.fontSize = '20px'; });
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await unavailable.scrollIntoViewIfNeeded();
    await expect(unavailable).toBeInViewport();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  }
  expect(api.writes).toEqual([]);
});
