import { expect, type Locator, type Page } from '@playwright/test';

export async function expectActionMenuIcons(menu: Locator) {
  await expect(menu).toBeVisible();
  const items = menu.getByRole('menuitem');
  expect(await items.count()).toBeGreaterThan(0);
  for (const item of await items.all()) {
    const icon = item.locator(':scope > [data-app-icon]');
    await expect(icon).toHaveCount(1);
    await expect(icon).toBeVisible();
    await expect(icon).toHaveAttribute('aria-hidden', 'true');
  }
}

export const tableAction = (page: Page, label: string) => page.getByRole('menuitem', { name: label, exact: true, includeHidden: true });
export const tableActionMenuButton = (page: Page, label: string) =>
  page.locator('acorn-menu').filter({ has: tableAction(page, label) }).getByRole('button', { name: /^Actions for / });

export async function chooseTableAction(page: Page, label: string) {
  await tableActionMenuButton(page, label).click();
  await expectActionMenuIcons(page.getByRole('menu').filter({ has: tableAction(page, label) }));
  await tableAction(page, label).click();
}

export async function deleteKnowledgeBaseFile(page: Page, name: string) {
  await chooseTableAction(page, `Delete ${name}`);
  await page.getByRole('alertdialog', { name: 'Delete file?', exact: true }).getByRole('button', { name: 'Delete file', exact: true }).click();
}
