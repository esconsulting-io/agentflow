import type { Locator, Page } from '@playwright/test';

/** Select a membership action through the native row menu. The row scope disambiguates duplicate names. */
export async function removeAssignedResource(page: Page, name: string, options?: Parameters<Locator['click']>[0], within: Page | Locator = page) {
  await within.getByRole('button', { name: `Actions for ${name}`, exact: true }).click();
  const remove = page.getByRole('menuitem', { name: `Remove ${name}`, exact: true });
  await remove.click(options);
  // A defensive forced click on a disabled item leaves its menu open.
  if (options?.force && await remove.isVisible()) await page.keyboard.press('Escape');
}
