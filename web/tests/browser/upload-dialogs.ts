import { expect, type Locator, type Page } from '@playwright/test';

export const skillUploadDialog = (page: Page) => page.getByRole('dialog', { name: 'Upload skill', exact: true });
export const knowledgeBaseFileUploadDialog = (page: Page) => page.getByRole('dialog', { name: /^Upload files to / });
export const chatAttachmentDialog = (page: Page) => page.getByRole('dialog', { name: 'Attach files', exact: true });

export async function openSkillUpload(page: Page) {
  await page.getByRole('menuitem', { name: 'Upload skill', exact: true }).click();
  const dialog = skillUploadDialog(page);
  await expect(dialog).toBeVisible();
  return dialog;
}

export async function openSkillFileChooser(page: Page) {
  return browseFiles(page, await openSkillUpload(page));
}

export async function openKnowledgeBaseFileUpload(page: Page) {
  await page.locator('acorn-drawer[open] [data-collection-detail="Knowledge base details"]').getByRole('button', { name: 'Upload', exact: true }).click();
  const dialog = knowledgeBaseFileUploadDialog(page);
  await expect(dialog).toBeVisible();
  return dialog;
}

export async function openChatAttachmentUpload(page: Page) {
  await page.getByRole('menuitem', { name: 'Attach files', exact: true }).click();
  const dialog = chatAttachmentDialog(page);
  await expect(dialog).toBeVisible();
  return dialog;
}

async function browseFiles(page: Page, dialog: Locator) {
  const [chooser] = await Promise.all([
    page.waitForEvent('filechooser'),
    dialog.getByRole('button', { name: 'Choose files', exact: true }).click(),
  ]);
  return chooser;
}

export async function openChatAttachmentFileChooser(page: Page) {
  return browseFiles(page, await openChatAttachmentUpload(page));
}
