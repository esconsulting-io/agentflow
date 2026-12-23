import { availabilityButton } from './availability-actions';
import { expect, test } from '@playwright/test';
import { expectRowHighlight, keyboardFocus } from './table-row-highlight';

test.beforeEach(async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.route('**/api/runtime-config', async route => {
    const response = await route.fetch();
    const config = await response.json();
    await route.fulfill({ json: { ...config, mode: 'preview', agentflow: { ...config.agentflow, enabled: false } } });
  });
});

for (const [path, table, name] of [
  ['/context/files', 'Workspace files', 'customer-onboarding.md'],
  ['/lab/evals', 'Evaluation runs', 'Support onboarding'],
] as const) {
  test(`${table} highlights the whole single-link row on hover and keyboard focus`, async ({ page }) => {
    await page.goto(path);
    const link = page.getByRole('table', { name: table, exact: true }).getByRole('link', { name, exact: true });
    await expectRowHighlight(page, link, 'lighter-than-hover');
  });
}

test('Explorer highlights the whole row and keeps focus identifiable on a selected conversation', async ({ page }) => {
  await page.goto('/lab/explorer');
  const table = page.getByRole('table', { name: 'Conversations', exact: true });
  const link = table.getByRole('link', { name: 'Inviting a teammate', exact: true });
  await expectRowHighlight(page, link, 'lighter-than-hover');

  await link.press('Enter');
  await expect(page.getByRole('heading', { name: 'Inviting a teammate', exact: true })).toBeVisible();
  await expect(link.locator('xpath=ancestor::tr[1]')).toHaveAttribute('aria-selected', 'true');
  await keyboardFocus(page, link);
  await expect(link).toHaveCSS('text-decoration-line', 'underline');
});

test('Experiments highlights a single-link row and shows keyboard focus on both controls in a row with a disclosure', async ({ page }) => {
  await page.goto('/lab/experiments');
  const table = page.getByRole('table', { name: 'Experiments', exact: true });
  await expectRowHighlight(page, table.getByRole('link', { name: 'A clearer onboarding answer' }), 'lighter-than-hover');

  const link = table.getByRole('link', { name: 'Refund policy consistency', exact: true });
  const more = table.getByRole('button', { name: '+1 more candidates for Refund policy consistency' });
  for (const target of [link, more]) {
    await keyboardFocus(page, target);
    if (target === link) await expect(link).toHaveCSS('text-decoration-line', 'underline');
    else await expect(more).toHaveCSS('outline-style', 'solid');
  }
});

test('Agents highlights a single-link row and keeps the link underline beside a switch', async ({ page }) => {
  await page.goto('/configuration/agents');
  const table = page.getByRole('table', { name: 'Agents', exact: true });
  await expectRowHighlight(page, table.getByRole('link', { name: 'Main agent', exact: true }), 'lighter-than-hover');

  const link = table.getByRole('link', { name: 'Appointment Scheduler', exact: true });
  await expect(availabilityButton(table,'Appointment Scheduler')).toBeVisible();
  await keyboardFocus(page, link);
  await expect(link).toHaveCSS('text-decoration-line', 'underline');
});
