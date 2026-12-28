import { expect, test } from '@playwright/test';
import { chooseArtifactScope, installArtifacts, openArtifacts } from './artifacts-fixture';
import { viewportWidths } from './viewport-lanes';

test('Artifact intake and its discard confirmation resize without browser errors', { tag: '@viewport-matrix' }, async ({ page }) => {
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.addInitScript(() => {
    const seen: string[] = [];
    Object.assign(window, { artifactBrowserErrors: seen });
    window.addEventListener('error', event => seen.push(event.message));
  });
  const api = await installArtifacts(page);
  await openArtifacts(page);
  const launcher = page.getByRole('button', { name: 'New artifact', exact: true });
  const intake = page.getByRole('dialog', { name: 'New artifact', exact: true });
  const name = intake.getByRole('textbox', { name: 'Name (required)', exact: true });
  const confirmation = page.getByRole('alertdialog', { name: 'Unsaved artifact changes', exact: true });
  const scopeSwitcher = page.getByRole('button', { name: /^Switch scope\. Current:/ });

  await launcher.click();
  await name.fill('Resize draft');
  const widths = viewportWidths([1440, 390, 1440, 390, 1440]);
  for (const width of widths) {
    await page.setViewportSize({ width, height: 844 });
    await expect(intake).toBeInViewport();
    await expect(name).toHaveValue('Resize draft');
    await expect(scopeSwitcher).toHaveCount(0);
  }

  await page.keyboard.press('Escape');
  for (const width of widths) {
    await page.setViewportSize({ width, height: 844 });
    await expect(confirmation).toBeInViewport();
  }
  await confirmation.getByRole('button', { name: 'Keep editing', exact: true }).click();
  await expect(name).toHaveValue('Resize draft');
  await expect(name).toBeFocused();

  await page.keyboard.press('Escape');
  await confirmation.getByRole('button', { name: 'Discard changes', exact: true }).click();
  await expect(intake).toHaveCount(0);
  await expect(launcher).toBeFocused();

  const openNavigation = page.getByRole('button', { name: 'Open navigation', exact: true });
  if (await openNavigation.isVisible()) await openNavigation.click();
  await chooseArtifactScope(page, 'operations');

  expect(api.calls.every(call => call.method === 'GET')).toBe(true);
  expect(errors).toEqual([]);
  expect(await page.evaluate(() => (window as unknown as { artifactBrowserErrors: string[] }).artifactBrowserErrors)).toEqual([]);
});

test('Artifacts browser Back retires its intake without a ResizeObserver loop', async ({ page }) => {
  await page.addInitScript(() => {
    const errors: string[] = [];
    Object.assign(window, { artifactBrowserErrors: errors });
    window.addEventListener('error', event => errors.push(event.message));
  });
  const api = await installArtifacts(page);
  await page.goto('/configuration/agents');
  const navigation = page.getByRole('navigation', { name: 'Area pages', exact: true });
  await navigation.getByRole('link', { name: 'Artifacts', exact: true }).click();
  await page.getByRole('button', { name: 'New artifact', exact: true }).click();
  const intake = page.getByRole('dialog', { name: 'New artifact', exact: true });
  const name = intake.getByRole('textbox', { name: 'Name (required)', exact: true });
  const confirmation = page.getByRole('alertdialog', { name: 'Unsaved artifact changes', exact: true });

  await name.fill('History draft');
  await expect(navigation.getByRole('link', { name: 'Agents', exact: true })).toHaveCount(0);
  await page.keyboard.press('Escape');
  await confirmation.getByRole('button', { name: 'Keep editing', exact: true }).click();
  await expect(name).toHaveValue('History draft');

  await page.goBack();
  await confirmation.getByRole('button', { name: 'Keep editing', exact: true }).click();
  await expect(page).toHaveURL(/\/configuration\/artifacts/);
  await expect(name).toHaveValue('History draft');
  await page.goBack();
  await confirmation.getByRole('button', { name: 'Discard changes', exact: true }).click();
  await expect(page).toHaveURL(/\/configuration\/agents/);
  await expect(intake).toHaveCount(0);
  await expect(page.getByRole('link', { name: 'Appointment Scheduler', exact: true })).toBeVisible();
  await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  expect(api.calls.every(call => call.method === 'GET')).toBe(true);
  expect(await page.evaluate(() => (window as unknown as { artifactBrowserErrors: string[] }).artifactBrowserErrors)).toEqual([]);
});
