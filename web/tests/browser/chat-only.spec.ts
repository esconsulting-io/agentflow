import { expect, test } from '@playwright/test';
import { sdkChatApi } from '../fixtures/sdk-chat-api';
import { grantAccessToken } from './auth0-fixture';
import { connectLiveChat, waitForChatComposer } from './chat-live-fixture';

const notice = 'This is a shared site. <b>Others</b> can see what you type and upload.';

test('a chat-only user reads the notice, signs in from an admin link and chats without one refused request', async ({ context, page }) => {
  const wire = sdkChatApi(), fetcher = wire.fetcher, refused: string[] = [], errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  wire.answer('Hello from the chat-only site.');
  wire.fetcher = async (input, init) => {
    const path = new URL(input instanceof Request ? input.url : input).pathname;
    const response = path.includes('/admin/') || path.includes('/standalone/')
      ? Response.json({ detail: 'Tenant admin permission required.' }, { status: 403 }) : await fetcher(input, init);
    if (response.status === 403) refused.push(path);
    return response;
  };
  grantAccessToken(context, { permissions: ['agentflow:conversations'] });
  await page.route('**/api/runtime-config', async route => {
    const config = await (await route.fetch()).json();
    await route.fulfill({ json: { ...config, app: { ...config.app, notice }, agentflow: { ...config.agentflow, scopes: ['agentflow:conversations'], workspace: 'chat' } } });
  });
  const siteNotice = page.getByRole('complementary', { name: 'Site notice', exact: true });
  await page.goto('/');
  await expect(page.getByRole('button', { name: 'Sign in', exact: true })).toBeVisible();
  await expect(siteNotice).toHaveText(notice);
  const { close } = await connectLiveChat(context, page, wire, '/configuration/cost');
  try {
    const editor = await waitForChatComposer(page);
    await expect(siteNotice).toHaveText(notice);
    await expect(page).toHaveURL(/\/chat\/conversations$/);
    await editor.fill('Hello');
    await editor.press('Enter');
    await expect(page.getByText('Hello from the chat-only site.', { exact: true })).toBeVisible();

    await page.goto('/lab/explorer');
    await waitForChatComposer(page);
    await expect(page).toHaveURL(/\/chat\/conversations$/);
    await expect(page.getByRole('navigation', { name: 'Product areas' })).toHaveCount(0);
    await expect(page.getByRole('alert')).toHaveCount(0);
    expect(refused).toEqual([]);
    expect(wire.calls.some(call => call.method === 'POST' && call.path.endsWith('/chat'))).toBe(true);
    await expect(page.getByRole('button', { name: 'Sign out', exact: true })).toBeVisible();
    expect(errors).toEqual([]);
  } finally { await close(); }
});
