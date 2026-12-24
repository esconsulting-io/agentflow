import { copyFile } from 'node:fs/promises';
import { expect, test } from '@playwright/test';
import { installSkillImport, skillPackage } from '../fixtures/skills/sp03';
import { openSkillFileChooser } from './upload-dialogs';
import { clickSettledClose } from './drawer-actions';

const output = process.env.ACTION_PLACEMENT_CAPTURE_DIR;

test('Skill Import keeps its header Close and footer Save reachable in a short drawer', async ({page}, info) => {
  await page.setViewportSize({ width: 1440, height: 950 });
  await installSkillImport(page);
  await page.goto('/configuration/skills');
  await expect(page.getByRole('table', { name: 'Skills', exact: true })).toBeVisible();
  const catalogFile = info.outputPath('skill-catalog.png');
  await page.screenshot({ path: catalogFile, animations: 'disabled' });
  if (output) await copyFile(catalogFile, output + '/skill-catalog.png');
  await page.getByRole('button', { name: 'Create', exact: true }).click();
  await (await openSkillFileChooser(page)).setFiles(skillPackage);
  const drawer = page.getByRole('dialog', { name: 'New skill', exact: true });
  const dismiss = drawer.locator('header').getByRole('button', { name: 'Close import', exact: true });
  const footer = drawer.locator('footer');
  const save = footer.getByRole('button', { name: 'Save', exact: true });
  await expect(dismiss).toBeVisible();
  await expect(footer.getByRole('button')).toHaveCount(1);
  const file = info.outputPath('skill-import.png');
  await page.screenshot({ path: file, animations: 'disabled' });
  if (output) await copyFile(file, output + '/skill-import.png');

  await page.setViewportSize({ width: 390, height: 500 });
  await drawer.locator('[data-acorn-drawer-body]').evaluate(body => { body.scrollTop = body.scrollHeight; });
  await expect(dismiss).toBeInViewport({ ratio: 1 });
  await expect(save).toBeInViewport({ ratio: 1 });
  await drawer.getByRole('textbox', { name: 'Name (required)', exact: true }).fill('Updated appointment guide');
  await clickSettledClose(dismiss);
  const confirmation = page.getByRole('alertdialog');
  await expect(confirmation).toBeVisible();
  await confirmation.getByRole('button', { name: 'Keep editing' }).click();
  await expect(drawer.getByRole('textbox', { name: 'Name (required)', exact: true })).toHaveValue('Updated appointment guide');
  await page.keyboard.press('Escape');
  await expect(confirmation).toBeVisible();
  await confirmation.getByRole('button', { name: /Discard/ }).click();
  await expect(drawer).toBeHidden();
  await expect(page.getByRole('button', { name: 'Create', exact: true })).toBeFocused();

});
