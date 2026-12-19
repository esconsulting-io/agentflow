import { expect, test } from '@playwright/test';

const prototype = '/tests/browser/probes/artifact-catalog.html';
const previewPanel = 'acorn-split-layout > acorn-panel[slot="companion"][label="Artifact preview"]';

test.use({ reducedMotion: 'reduce' });

test('artifact prototype returns focus to the catalog when saving moves a row into a different display group', async ({ page }) => {
  await page.goto(prototype);
  await page.getByRole('tab', { name: 'Inline', exact: true }).click();
  const openBrief = page.getByRole('button', { name: 'View Quarterly brief details', exact: true });
  await openBrief.press('Enter');
  const drawer = page.getByRole('dialog', { name: 'Quarterly brief', exact: true });
  const drawerWidth = (await drawer.boundingBox())?.width;
  expect(drawerWidth).toBeGreaterThan(0);
  await drawer.getByRole('button', { name: 'Edit artifact', exact: true }).click();
  const editor = page.getByRole('dialog', { name: 'Edit Quarterly brief', exact: true });
  await expect.poll(async () => (await editor.boundingBox())?.width).toBe(drawerWidth);
  await editor.getByRole('combobox', { name: 'Display mode' }).click();
  await page.getByRole('option', { name: 'Side panel', exact: true }).click();
  await editor.getByRole('button', { name: 'Save changes' }).click();
  await drawer.getByRole('button', { name: 'Preview artifact', exact: true }).click();
  await expect(drawer.locator(previewPanel).getByRole('region', { name: 'Quarterly brief', exact: true })).toBeVisible();
  await page.keyboard.press('Escape');
  await drawer.getByRole('button', { name: 'Close artifact details' }).click();
  await expect(page.getByRole('heading', { name: 'Artifacts', exact: true, level: 1 })).toBeFocused();
  await expect(page.getByRole('tab', { name: 'Inline', exact: true })).toHaveAttribute('aria-selected', 'true');
  await expect(openBrief).toHaveCount(0);
  await page.getByRole('tab', { name: 'Panel', exact: true }).click();
  await expect(openBrief).toBeVisible();
});

test('artifact prototype keeps the focused instructions field above the floating save bar on a phone', async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 740 });
  await page.goto(prototype + '?artifact=quarterly_brief');
  await page.getByRole('button', { name: 'Edit artifact', exact: true }).press('Enter');
  const editor = page.getByRole('dialog', { name: 'Edit Quarterly brief', exact: true });
  const instructions = editor.getByRole('textbox', { name: 'Agent instructions' });
  await instructions.fill('Include the renewal owner and date.');
  const save = editor.getByRole('button', { name: 'Save changes' });
  await expect(save).toBeInViewport();
  await expect(instructions).toBeFocused();
  const status = editor.getByRole('status').filter({ hasText: 'There are unsaved changes' });
  await expect.poll(async () => {
    const fieldBounds = await instructions.boundingBox();
    const statusBounds = await status.boundingBox();
    return fieldBounds && statusBounds ? fieldBounds.y + fieldBounds.height - statusBounds.y : Infinity;
  }).toBeLessThanOrEqual(0);
  await instructions.press('Escape');
  const confirmation = page.getByRole('alertdialog', { name: 'Unsaved artifact changes' });
  await confirmation.getByRole('button', { name: 'Keep editing' }).click();
  await expect(instructions).toHaveValue('Include the renewal owner and date.');
  await save.click();
  const drawer = page.getByRole('dialog', { name: 'Quarterly brief', exact: true });
  await drawer.getByRole('tab', { name: 'Agent instructions' }).click();
  await expect(drawer.getByText('Include the renewal owner and date.')).toBeVisible();
});

test('artifact prototype preserves the draft and focuses the split details after resizing mid-edit', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 740 });
  await page.goto(prototype + '?layout=split');
  await page.getByRole('button', { name: 'View Quarterly brief details' }).click();
  await page.getByRole('button', { name: 'Edit artifact', exact: true }).click();
  const name = page.getByRole('textbox', { name: 'Name', exact: true });
  await name.fill('Renewal handoff');
  await page.setViewportSize({ width: 1440, height: 860 });
  await expect(name).toHaveValue('Renewal handoff');
  await page.getByRole('button', { name: 'Save changes' }).click();
  await expect(page.getByRole('heading', { name: 'Renewal handoff', exact: true })).toBeFocused();
});

test('artifact prototype compares MDX example values and rejects non-finite numbers', async ({ page }) => {
  await page.goto(prototype + '?artifact=renewal_summary');
  const edit = page.getByRole('button', { name: 'Edit artifact', exact: true });
  await edit.click();
  const data = page.getByRole('textbox', { name: 'Example data', exact: true });
  const save = page.getByRole('button', { name: 'Save changes', exact: true });
  await data.fill('{"/summary":"Confirm the renewal date.","title":"Renewal check"}');
  await save.click();
  const preview = page.getByRole('button', { name: 'Preview artifact', exact: true });
  await preview.click();
  await expect(page.locator(previewPanel).getByText('Confirm the renewal date.', { exact: true })).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(preview).toBeFocused();
  await edit.click();
  await data.fill('{"title":"Renewal check","/summary":"Confirm the renewal date."}');
  await expect(save).toBeHidden();
  await data.fill('{"title":"Renewal check","/summary":1e999}');
  await save.click();
  await expect(page.getByText('Use finite numbers in the example data.')).toBeVisible();
  await expect(data).toBeFocused();
});

test('artifact prototype restores keyboard focus between the report panel and its chat item', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 860 });
  await page.goto(prototype + '?artifact=report');
  const drawer = page.getByRole('dialog', { name: 'Report', exact: true });
  const preview = drawer.getByRole('button', { name: 'Preview artifact', exact: true });
  const drawerWidth = (await drawer.boundingBox())?.width;
  expect(drawerWidth).toBeGreaterThan(0);
  await preview.click();
  const companion = drawer.locator(previewPanel);
  await expect(companion.getByRole('heading', { name: 'Artifact preview', exact: true })).toBeFocused();
  await expect.poll(async () => (await drawer.boundingBox())?.width).toBe(drawerWidth);
  const title = companion.getByRole('heading', { name: 'Quarterly renewal review', exact: true });
  const close = companion.getByRole('button', { name: 'Close artifact preview' });
  await expect(title).toBeVisible();
  await close.press('Enter');
  const item = companion.getByRole('button', { name: 'Open Quarterly renewal review' });
  await expect(item).toBeFocused();
  const card = companion.locator('[data-acorn-artifact-card]');
  await expect(card).toBeVisible();
  const cardFits = await card.evaluate(element => {
    const card = element.getBoundingClientRect();
    const pane = element.closest('acorn-panel[slot="companion"]')?.getBoundingClientRect();
    return !!pane && card.width > 0 && card.left >= pane.left && card.right <= pane.right;
  });
  expect(cardFits).toBe(true);
  await item.press('Enter');
  await expect(title).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(preview).toBeFocused();
  const instructionTab = drawer.getByRole('tab', { name: 'Agent instructions' });
  await instructionTab.click();
  await expect(instructionTab).toHaveAttribute('aria-selected', 'true');
  await expect.poll(() => instructionTab.evaluate(tab => getComputedStyle(tab, '::after').borderBlockEndWidth)).toBe('2px');
});
