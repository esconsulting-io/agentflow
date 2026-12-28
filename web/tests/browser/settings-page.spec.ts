import { expect, test } from '@playwright/test';

for (const mode of ['controlled', 'uncontrolled']) {
  test(`SettingsPage reveals and focuses an invalid field with ${mode} tabs`, async ({ page }) => {
    await page.goto('/tests/browser/probes/settings-page.html');
    await page.getByRole('radio', { name: mode, exact: true }).check();
    await expect(page.getByRole('tab', { name: 'General', exact: true })).toHaveAttribute('aria-selected', 'true');
    await page.getByRole('button', { name: 'Validate settings' }).click();
    await expect(page.getByRole('tab', { name: 'Instructions', exact: true })).toHaveAttribute('aria-selected', 'true');
    await expect(page.getByRole('textbox', { name: 'Required instructions' })).toBeFocused();
  });
}

test('accepted keyboard tab changes keep focus in the final panel', async ({ page }) => {
  await page.goto('/tests/browser/probes/settings-page.html');
  await page.getByRole('tab', { name: 'General', exact: true }).click();
  for (const [key, name] of [['ArrowRight', 'Instructions'], ['ArrowLeft', 'General'], ['ArrowRight', 'Instructions']]) {
    await page.keyboard.press(key);
    await expect(page.getByRole('tab', { name, exact: true })).toBeFocused();
    await expect(page.getByRole('tab', { name, exact: true })).toHaveAttribute('aria-selected', 'true');
  }
  await expect(page.getByRole('tab', { name: 'Instructions', exact: true })).toHaveAttribute('aria-selected', 'true');
  await page.getByRole('textbox', { name: 'Required instructions' }).focus();
  await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  await expect(page.getByRole('textbox', { name: 'Required instructions' })).toBeFocused();
});

test('a controlled owner can reject changes without leaving focus in a hidden panel', async ({ page }) => {
  const validationErrors: string[] = [];
  page.on('console', message => {
    if (message.type() === 'error' && message.text().includes('invalid form control')) validationErrors.push(message.text());
  });
  await page.goto('/tests/browser/probes/settings-page.html');
  await page.getByRole('radio', { name: 'reject', exact: true }).check();
  await page.getByRole('tab', { name: 'General', exact: true }).focus();
  await page.keyboard.press('ArrowRight');
  await expect(page.getByRole('tab', { name: 'General', exact: true })).toHaveAttribute('aria-selected', 'true');
  await expect(page.getByRole('tab', { name: 'General', exact: true })).toBeFocused();
  await page.getByRole('button', { name: 'Validate settings' }).click();
  await expect(page.getByRole('tab', { name: 'General', exact: true })).toHaveAttribute('aria-selected', 'true');
  await expect(page.getByRole('tab', { name: 'General', exact: true })).toBeFocused();
  await expect(page.getByRole('textbox', { name: 'Required instructions' })).toBeHidden();
  await page.getByRole('radio', { name: 'uncontrolled', exact: true }).check();
  await expect(page.getByRole('tab', { name: 'General', exact: true })).toHaveAttribute('aria-selected', 'true');
  expect(validationErrors).toEqual([]);
});
