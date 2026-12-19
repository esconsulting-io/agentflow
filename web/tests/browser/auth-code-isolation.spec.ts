import { expect, test } from '@playwright/test';
import { orderAuthorizations } from './auth0-fixture';
import { connect } from './sdk-workspace-fixture';
import { startupStatus } from './startup-status';

test('overlapping silent and interactive sign-in retain their own authorization nonce', async ({ page, context }) => {
  const { auth } = await connect(context, page);
  await expect(page.getByRole('link', { name: 'SDK Specialist', exact: true })).toBeVisible();
  let requestSilent!: () => void;
  const silentRequested = new Promise<void>(resolve => { requestSilent = resolve; });
  let interactiveBound!: () => void;
  const bound = new Promise<void>(resolve => { interactiveBound = resolve; });
  const order: string[] = [];
  orderAuthorizations(context, {
    before(url) {
      if (url.searchParams.get('response_mode') === 'web_message') {
        order.push('silent requested');
        requestSilent();
        return bound;
      }
    },
    after(url) {
      if (url.searchParams.get('response_mode') === 'web_message') order.push('silent bound');
      else { order.push('interactive bound');interactiveBound(); }
    },
  });
  await page.evaluate(() => { for (const key of Object.keys(localStorage)) if (key.startsWith('@@auth0spajs@@')) localStorage.removeItem(key); });
  await page.reload({ waitUntil: 'domcontentloaded' });
  await silentRequested;
  await expect(startupStatus(page)).toBeVisible();
  await expect(page.getByRole('button', { name: 'Sign in', exact: true })).toHaveCount(0);
  const interactive = await context.newPage();
  try {
    await interactive.goto('/');
    await interactive.getByRole('button', { name: 'Sign in', exact: true }).click();
    await expect(interactive.getByRole('heading', { name: "You're signed in", exact: true })).toBeVisible();
  } finally {
    interactiveBound();
    await interactive.close();
  }
  await expect.poll(auth.tokenRequests).toBe(3);
  expect(order).toEqual(['silent requested', 'interactive bound', 'silent bound']);
  await expect(page.getByRole('link', { name: 'SDK Specialist', exact: true })).toBeVisible();
  await expect(page.getByText('Sign-in could not be completed. Please sign in again.', { exact: true })).toHaveCount(0);
});
