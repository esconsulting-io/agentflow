import type { Page } from '@playwright/test';

export const toolCreateButton = (page: Page) => page.getByRole('button', { name: 'Create tool', exact: true });
export async function toolCreationMenu(page: Page) {
  await toolCreateButton(page).click();
  return page.getByRole('menu', { name: 'Create tool', exact: true });
}
export async function createToolVia(page: Page, action: 'Create via chat' | 'Upload tool') {
  const menu = await toolCreationMenu(page);
  await menu.getByRole('menuitem', { name: action, exact: true }).click();
}
