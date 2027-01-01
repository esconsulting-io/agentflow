import { expect, test, type Page } from '@playwright/test';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';

async function openFixture(page: Page, wire: ReturnType<typeof sdkChatApi>, otherId = savedChatId, fetcher = wire.fetcher, infoExample = false) {
  await page.route('**/fixture-sdk/api/v1/**', async route => {
    const request = route.request();
    const method = request.method();
    const response = await fetcher(request.url(), {
      method, headers: await request.allHeaders(), body: request.postDataBuffer() as BodyInit | null,
    });
    await route.fulfill({
      status: response.status,
      headers: Object.fromEntries(response.headers),
      body: Buffer.from(await response.arrayBuffer()),
    });
  });

  const params = new URLSearchParams({
    conversation: savedChatId, other: otherId, tenant: wire.base.identity.tenant,
  });
  if (infoExample) params.set('info-example', '');
  await page.goto('/tests/browser/fixtures/agentflow-conversation.html?' + params);
}

test('a host can embed, continue and switch a saved conversation through the SDK', async ({ page }) => {
  const wire = sdkChatApi();
  const otherId = '10000000-0000-4000-8000-000000000009';
  wire.conversations.set(otherId, {
    ...wire.conversations.get(savedChatId), id: otherId, title: 'Read-only conversation',
    access_level: 'viewer', owner_user_id: null,
  });
  wire.messages.set(otherId, [{ id: 'different-answer', role: 'assistant', content: 'This is the other conversation.' }]);
  wire.answer('The project notes list two open actions.');
  await openFixture(page, wire, otherId);
  const editor = page.getByRole('textbox', { name: 'Message', exact: true });
  await expect(page.getByRole('heading', { name: 'Saved conversation' })).toBeVisible();
  await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
  const frame = page.locator('.acorn-chat-workflow__composer-frame');
  const expectFocusedComposer = async () => {
    await expect(editor).toBeFocused();
    await expect(frame).toHaveCSS('background-color', 'rgb(255, 255, 255)');
    const focusFill = await editor.evaluate(node => {
      const probe = document.createElement('span');
      probe.style.backgroundColor = 'color-mix(in srgb, var(--acorn-fg) 10%, var(--acorn-bg-surface))';
      node.parentElement!.append(probe);
      const color = getComputedStyle(probe).backgroundColor;
      probe.remove();
      return color;
    });
    await expect(editor).toHaveCSS('background-color', focusFill);
    await expect(frame).toHaveCSS('outline-style', 'none');
    await expect(editor).toHaveCSS('outline-style', 'none');
  };
  await editor.click();
  await expectFocusedComposer();
  await editor.fill('Can you summarize the open actions?');
  await editor.press('Enter');
  await expect(page.getByText('The project notes list two open actions.', { exact: true })).toBeVisible();
  expect(wire.calls.find(call => call.method === 'POST' && call.path.endsWith('/chat'))?.body).toMatchObject({
    conversation_id: savedChatId, message: 'Can you summarize the open actions?',
  });
  expect(wire.calls.some(call => call.method === 'GET' && call.path === '/api/v1/conversations')).toBe(false);

  await editor.fill('I have another question');
  await editor.press('Tab');
  await page.keyboard.press('Shift+Tab');
  await expectFocusedComposer();
  await page.setViewportSize({ width: 390, height: 213 });
  await expect.poll(async () => (await page.locator('acorn-message-scroller').boundingBox())?.height ?? 0).toBeGreaterThan(24);
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeInViewport();
  await page.setViewportSize({ width: 390, height: 700 });
  const switchConversation = page.getByRole('button', { name: 'Open another conversation' });
  await switchConversation.click();
  await page.getByRole('button', { name: 'Keep chatting', exact: true }).click();
  await expect(switchConversation).toBeFocused();
  await expect(editor).toHaveText('I have another question');
  await switchConversation.click();
  await page.getByRole('button', { name: 'Discard drafts and leave', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Read-only conversation' })).toBeVisible();
  await expect(page.getByText('This is the other conversation.', { exact: true })).toBeVisible();
  await expect(page.getByText('I have another question', { exact: true })).toHaveCount(0);
  await expect(page.getByText('The project notes list two open actions.', { exact: true })).toHaveCount(0);
  await expect(editor).not.toBeEditable();
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeDisabled();
});

test('history retries a transient failure and offers recovery when it stays unavailable', async ({ page }) => {
  const wire = sdkChatApi();
  let failedReads = 0;
  let failuresRemaining = 1;
  await openFixture(page, wire, savedChatId, (input, init) => {
    if (String(input).endsWith('/conversations/' + savedChatId) && failuresRemaining > 0) {
      failuresRemaining--;
      failedReads++;
      return Promise.resolve(Response.json({ detail: 'Service unavailable' }, { status: 503 }));
    }
    return wire.fetcher(input, init);
  });
  await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
  expect(failedReads).toBe(1);
  await expect(page.getByRole('button', { name: 'Retry loading conversation' })).toHaveCount(0);

  failuresRemaining = 2;
  await page.reload();
  const notice = page.getByRole('alert').filter({ hasText: 'Couldn’t load this conversation.' });
  const retry = page.getByRole('button', { name: 'Retry loading conversation', exact: true });
  await expect(notice).toHaveCount(1);
  await expect(notice).toBeVisible();
  expect(failedReads).toBe(3);
  await expect(page.getByRole('textbox', { name: 'Message', exact: true })).not.toBeEditable();
  await retry.press('Enter');
  await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
  await expect(notice).toHaveCount(0);
});

test('host configuration closes an open info read and discards its late response', async ({ page }) => {
  const wire = sdkChatApi();
  let diagnosticsRequests = 0;
  let release!: () => void;
  const paused = new Promise<void>(resolve => { release = resolve; });
  try {
    await openFixture(page, wire, savedChatId, async (input, init) => {
      if (!String(input).endsWith('/conversations/' + savedChatId + '/info')) return wire.fetcher(input, init);
      const attempt = ++diagnosticsRequests;
      if (attempt === 1) await paused;
      return Response.json({ conversation_id: savedChatId, owner_user_id: null, total_cost_usd: '0',
        message_count: attempt === 1 ? 91 : 2, tool_call_count: 0, artifact_count: 0, duration_seconds: 1 });
    }, true);
    const trigger = page.getByRole('button', { name: 'Conversation info', exact: true });
    const toggle = page.getByRole('button', { name: 'Toggle conversation info' });
    const popover = page.getByRole('dialog', { name: 'Conversation info', exact: true });
    await expect(page.getByText('My saved answer')).toBeVisible();
    await expect(trigger).toHaveCount(0);
    expect(diagnosticsRequests).toBe(0);
    await toggle.click();
    await trigger.click();
    await expect.poll(() => diagnosticsRequests).toBe(1);
    await expect(popover.getByRole('status')).toBeVisible();
    await toggle.evaluate(button => (button as HTMLButtonElement).click());
    await expect(trigger).toHaveCount(0);
    await expect(popover).toBeHidden();
    release();
    await toggle.click();
    expect(diagnosticsRequests).toBe(1);
    await trigger.click();
    await expect(popover.locator('dd').nth(2)).toHaveText('2');
    expect(diagnosticsRequests).toBe(2);
  } finally {
    release();
  }
});
