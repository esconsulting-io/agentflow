import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { installSkillContext } from '../fixtures/skills/sp12';

const editor = (page: Page) => page.locator('acorn-panel[label="Skill editor"]');
const details = (page: Page) => page.locator('acorn-panel[label="Skill details"]');
const leave = (page: Page) => page.getByRole('alertdialog', { name: 'Unsaved skill changes', exact: true });
const agents = (page: Page) => page.getByRole('navigation', { name: 'Area pages', exact: true }).getByRole('link', { name: 'Agents', exact: true });
async function edit(page: Page, description: string) {
  await page.getByRole('button', { name: 'Open appointment-scheduling', exact: true }).click();
  await details(page).getByRole('button', { name: 'Edit', exact: true }).click();
  await editor(page).getByRole('textbox', { name: 'Description', exact: true }).fill(description);
}
const unloadAllowed = (page: Page) => page.evaluate(() => window.dispatchEvent(new Event('beforeunload', { cancelable: true })));

test('Skills dirty sidebar links and both browser history directions share one Keep/Discard owner', async ({ page }) => {
  const api = await installSkillContext(page); await page.setViewportSize({ width: 1440, height: 1000 });
  await page.goto('/configuration/agents');
  await page.getByRole('navigation', { name: 'Area pages', exact: true }).getByRole('link', { name: 'Skills', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Create', exact: true })).toBeEnabled();
  await agents(page).click(); await page.goBack(); await edit(page, 'Retained across history');
  expect(await unloadAllowed(page)).toBe(false);
  await agents(page).press('Enter'); await expect(leave(page)).toHaveCount(1);
  await leave(page).getByRole('button', { name: 'Keep editing', exact: true }).click();
  await page.goBack(); await expect(leave(page)).toHaveCount(1);
  await leave(page).getByRole('button', { name: 'Keep editing', exact: true }).click();
  await expect(page).toHaveURL(/\/configuration\/skills/);
  await page.goForward(); await expect(leave(page)).toHaveCount(1);
  await leave(page).getByRole('button', { name: 'Keep editing', exact: true }).click();
  await expect(editor(page).getByRole('textbox', { name: 'Description', exact: true })).toHaveValue('Retained across history');
  await page.goForward(); await leave(page).getByRole('button', { name: 'Discard changes', exact: true }).click();
  await expect(page).toHaveURL(/\/configuration\/agents/); expect(await unloadAllowed(page)).toBe(true);
  expect(api.operations).toEqual([]);
});

test('Skills dirty context changes wait for Discard and Keep returns to the visible scope trigger', async ({ page }) => {
  const api = await installSkillContext(page); await page.setViewportSize({ width: 1440, height: 1000 });
  await page.goto('/configuration/skills'); await edit(page, 'Keep original target');
  const scope = page.getByRole('button', { name: /^Switch product and scope\. Current:/ }).filter({ visible: true });
  async function requestBoreal() {
    await scope.press('Enter'); const picker = page.locator('[data-acorn-popover-content]:visible').filter({ has: page.getByRole('heading', { name: 'Switch product and scope', exact: true }) });
    await picker.getByRole('combobox', { name: 'Product', exact: true }).click();
    await page.getByRole('option', { name: 'Boreal', exact: true }).click();
    await picker.getByRole('button', { name: 'Apply context', exact: true }).click();
    await expect(leave(page)).toHaveCount(1);
  }
  await requestBoreal(); await leave(page).getByRole('button', { name: 'Keep editing', exact: true }).click();
  await expect(scope).toHaveAccessibleName(/Customer success$/); await expect(scope).toBeFocused();
  await expect(editor(page).getByRole('textbox', { name: 'Description', exact: true })).toHaveValue('Keep original target');
  await requestBoreal(); await leave(page).getByRole('button', { name: 'Discard changes', exact: true }).click();
  await expect(scope).toHaveAccessibleName(/Boreal$/); await expect(editor(page)).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Open meeting-notes', exact: true })).toBeVisible();
  expect(api.operations).toEqual([]);
});

test('pending and unknown Skills saves block Back, unload and both scope controls until confirmation', async ({ page }) => {
  const api = await installSkillContext(page); let release!: () => void;
  api.beforeWrite = () => new Promise<void>(resolve => { release = resolve; }); api.readbackFailures = 1;
  await page.setViewportSize({ width: 1440, height: 1000 }); await page.goto('/configuration/agents');
  await page.getByRole('navigation', { name: 'Area pages', exact: true }).getByRole('link', { name: 'Skills', exact: true }).click();
  await edit(page, 'Pending original target'); await editor(page).getByRole('button', { name: 'Save changes', exact: true }).click();
  await expect.poll(() => api.operations.length).toBe(1);
  const scopes = page.locator('button[data-acorn-popover-trigger][aria-label^="Switch product and scope. Current:"]');
  await expect(scopes).toHaveCount(2); await expect(scopes.nth(0)).toBeDisabled(); await expect(scopes.nth(1)).toBeDisabled();
  expect(await unloadAllowed(page)).toBe(false); await page.goBack(); await expect(page).toHaveURL(/\/configuration\/skills/); await expect(editor(page)).toBeVisible();
  release(); await expect(editor(page).getByRole('button', { name: 'Check saved state', exact: true })).toBeVisible();
  expect(await unloadAllowed(page)).toBe(false); await page.goBack(); await expect(page).toHaveURL(/\/configuration\/skills/);
  await editor(page).getByRole('button', { name: 'Check saved state', exact: true }).click(); await expect(details(page)).toContainText('Pending original target');
  await page.goBack(); await expect(page).toHaveURL(/\/configuration\/agents/);
  expect(api.operations).toHaveLength(1); expect(api.operations[0]!.url.searchParams.get('scopeId')).toBe('customer-success');
});
