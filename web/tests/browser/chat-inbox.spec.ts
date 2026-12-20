import { expect, test, type Page } from '@playwright/test';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat } from './chat-live-fixture';

const inbox = '/chat/conversations?layout=inbox';
const list = (page: Page) => page.getByRole('list', { name: 'Conversations', exact: true });
const row = (page: Page, name: string) => list(page).getByRole('button', { name, exact: true });
const back = (page: Page) => page.getByRole('button', { name: 'Return to list', exact: true });

test('Inbox starts with the list, opens a keyboard selection beside it and reloads the selected conversation', async ({ page, context }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const wire = sdkChatApi();
  Object.assign(wire.base.core.roots[0]!, { icon: 'artificial-intelligence', icon_display: 'artificial-intelligence' });
  const { close } = await connectLiveChat(context, page, wire, inbox);
  try {
    const saved = row(page, 'Saved conversation');
    await expect(saved).toBeVisible();
    await expect(list(page).locator('use[href$="#brain"]').first()).toBeVisible();
    await expect(page.getByRole('textbox', { name: 'Message' })).toBeHidden();
    expect(wire.calls.some(call => call.path.endsWith('/messages'))).toBe(false);
    await saved.press('Enter');
    await expect(page.getByText('My saved answer')).toBeVisible();
    await expect(saved).toHaveAttribute('aria-current', 'true');
    await expect(page.getByRole('heading', { name: 'Saved conversation' })).toBeVisible();
    await expect(page).toHaveURL(new RegExp('conversation=' + savedChatId));
    await page.reload();
    await expect(page.getByText('My saved answer')).toBeVisible();
    await expect(saved).toHaveAttribute('aria-current', 'true');
    await back(page).click();
    await expect(saved).toBeFocused();
    await expect(page).not.toHaveURL(/conversation=/);
  } finally { await close(); }
});

test('Inbox on a phone returns to the matching row with search, attention filter and draft intact', async ({ page, context }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const wire = sdkChatApi();
  const saved = wire.conversations.get(savedChatId)!;
  for (let i = 1; i < 50; i++) {
    const id = crypto.randomUUID();
    wire.conversations.set(id, { ...saved, id, title: 'Budget discussion ' + i });
  }
  const id = crypto.randomUUID();
  wire.conversations.set(id, { ...saved, id, title: 'Budget renewal' });
  wire.messages.set(id, [{ id: 'budget', role: 'assistant', content: 'Please confirm the budget.' }]);
  wire.markers.set('reply', {
    id: 'reply', conversation_id: id, user_id: null, kind: 'needs_reply', state: 'active',
    source_type: 'question_request', source_id: 'question', value: {},
    created_at: '2026-11-23T12:00:00Z', updated_at: '2026-11-23T12:00:00Z', resolved_at: null,
  });
  const { close } = await connectLiveChat(context, page, wire, inbox);
  try {
    const renewal = row(page, 'Budget renewal');
    const filter = page.getByRole('combobox', { name: 'Filter conversations' });
    await expect(row(page, 'Saved conversation')).toBeVisible();
    await filter.click();
    await page.getByRole('option', { name: 'Needs Approval' }).click();
    await expect(page.getByText('No conversations match this filter.', { exact: true })).toBeVisible();
    await expect(filter).toHaveAttribute('aria-expanded', 'false');
    await filter.click();
    await page.getByRole('option', { name: 'Needs Reply' }).click();
    await expect(renewal).toBeVisible();
    const search = page.getByRole('searchbox');
    await search.fill('Budget');
    await expect(list(page).getByRole('button')).toHaveCount(1);
    await renewal.press('Enter');
    await expect(page.getByText('Please confirm the budget.')).toBeVisible();
    await expect(list(page)).toBeHidden();
    const editor = page.getByRole('textbox', { name: 'Message', exact: true });
    await editor.fill('Keep this reply');
    await back(page).click();
    await expect(renewal).toBeFocused();
    await expect(search).toHaveValue('Budget');
    await expect(list(page).getByRole('button')).toHaveCount(1);
    await renewal.press('Enter');
    await expect(editor).toHaveText('Keep this reply');
    await back(page).click();
    await filter.click();
    await page.getByRole('option', { name: 'All conversations' }).click();
    await expect(row(page, 'Budget discussion 1')).toBeVisible();
    await expect(renewal).toBeVisible();
    await expect(row(page, 'Saved conversation')).toHaveCount(0);
  } finally { await close(); }
});

test('An empty Inbox waits for an explicit new conversation', async ({ page, context }) => {
  const wire = sdkChatApi();
  wire.conversations.clear();
  const { close } = await connectLiveChat(context, page, wire, inbox);
  try {
    await expect(page.getByText('No conversations yet.', { exact: true })).toBeVisible();
    await page.getByRole('button', { name: 'New conversation', exact: true }).click();
    await expect(page.getByRole('textbox', { name: 'Message', exact: true })).toBeVisible();
  } finally { await close(); }
});

test('Inbox retry recovers the collection without implicitly selecting the first conversation', async ({ page, context }) => {
  const wire = sdkChatApi();
  const request = 'GET /api/v1/conversations';
  wire.failures.set(request, 503);
  const { close } = await connectLiveChat(context, page, wire, inbox);
  try {
    await expect(page.locator('acorn-conversation-list acorn-empty-state[slot=error]').getByRole('alert')).toHaveText('Couldn’t load your conversations.');
    await expect(page.getByText('No conversations yet.', { exact: true })).toBeHidden();
    wire.failures.delete(request);
    await page.getByRole('button', { name: 'Retry loading conversations', exact: true }).click();
    await expect(row(page, 'Saved conversation')).toBeVisible();
    await expect(page.getByRole('textbox', { name: 'Message', exact: true })).toBeHidden();
  } finally { await close(); }
});
