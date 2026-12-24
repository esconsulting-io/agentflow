import { expect, type Page } from '@playwright/test';
import { installMentionDetails, openMention } from './mentions-mn02-fixture';
export async function installMentionEditor(page: Page) {
  const api = await installMentionDetails(page);
  api.details['mt-priority-A']!.source_config = { options: [
    { id: 'ch-low', name: 'Low', subtitle: 'This week' },
    { id: 'ch-high', name: 'High', subtitle: 'Act today' },
    { id: 'ch-urgent', name: 'Urgent', subtitle: 'Right now' },
  ], opaque: { retained: true } };
  return api;
}
export const mentionEditor = (page: Page) => page.locator('acorn-panel[label="Mention type editor"]');
export async function editMention(page: Page, name = 'Priority') {
  await openMention(page, name);
  const edit = page.getByRole('button', { name: 'Edit', exact: true });
  await expect(edit).toBeEnabled(); await expect(edit).not.toHaveAttribute('aria-disabled', 'true'); await edit.click();
  await expect(mentionEditor(page).getByLabel('Name (required)', { exact: true })).toBeVisible();
}
export async function chooseMention(page: Page, label: string, option: string) {
  await mentionEditor(page).getByRole('combobox', { name: label, exact: true }).click();
  await page.getByRole('option', { name: option, exact: true }).click();
}
