import { expect, test } from '@playwright/test';
import { openChatAttachmentUpload } from './upload-dialogs';

test.beforeEach(async ({ page }) => {
  await page.route('**/api/runtime-config', async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: 'preview', agentflow: { ...config.agentflow, enabled: false } } });
  });
});

const editor = (page: import('@playwright/test').Page) => page.getByRole('textbox', { name: 'Message', exact: true });

test('Chat previews earlier turns and jumps to the prompt while a new response streams', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1800, height: 660 });
  await page.goto('/chat/conversations');
  const conversations = page.getByRole('list', { name: 'Conversations', exact: true });
  await conversations.getByRole('button', { name: 'Research with Morgan', exact: true }).click();
  const turns = page.getByRole('navigation', { name: 'Conversation turns' });
  await expect(turns).toBeHidden();
  await editor(page).fill('Draft a follow-up for the launch team');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  const stop = page.getByRole('button', { name: 'Stop response', exact: true });
  await expect(stop).toBeVisible();
  const earlier = turns.getByRole('button', { name: 'Go to turn 1: Review the supplied launch notes.' });
  const latest = turns.getByRole('button', { name: 'Go to turn 2: Draft a follow-up for the launch team' });
  await earlier.hover();
  const preview = page.getByRole('tooltip');
  await expect(preview).toContainText('The launch notes agree with the review checklist.');
  await expect(preview).toHaveCSS('inline-size', '320px');
  await expect(preview).toHaveCSS('transform', 'matrix(1, 0, 0, 1, 8, 0)');
  await expect(preview.locator('acorn-card')).toHaveCSS('border-radius', '12px');
  await expect.poll(() => earlier.evaluate(button => {
    const tick = getComputedStyle(button, '::before');
    return [tick.inlineSize, tick.blockSize, tick.clipPath, tick.transitionDuration];
  })).toEqual(['24px', '2px', 'inset(0px round 2px)', '0.2s, 0.15s']);
  await page.screenshot({ path: testInfo.outputPath('conversation-turn-preview.png') });
  await earlier.click();
  const rows = page.locator('acorn-message-scroller:visible > ol > li');
  const earlierPrompt = rows.filter({ hasText: 'Review the supplied launch notes.' });
  await expect(earlierPrompt).toBeFocused();
  await expect(earlierPrompt).toBeInViewport();
  await expect(stop).toHaveCount(0, { timeout: 10_000 });
  await expect(earlierPrompt).toBeInViewport();
  await latest.focus();
  await latest.press('Enter');
  const latestPrompt = rows.filter({ hasText: 'Draft a follow-up for the launch team' });
  await expect(latestPrompt).toBeFocused();
  await expect.poll(() => latestPrompt.evaluate(node => {
    const viewport = node.closest('acorn-message-scroller')!.shadowRoot!.querySelector('.viewport')!;
    return Math.abs(node.getBoundingClientRect().top - viewport.getBoundingClientRect().top - 0.08 * viewport.clientHeight);
  })).toBeLessThan(1);
  await latest.focus();
  await page.setViewportSize({ width: 940, height: 660 });
  await expect(turns).toBeHidden();
  const viewport = page.getByRole('region', { name: 'Conversation messages', exact: true });
  await expect(viewport).toBeFocused();
  await viewport.press('Tab');
  await expect(viewport).not.toBeFocused();
  await expect(editor(page)).toBeVisible();
});

test('Chat uses the unified workspace layout, search, and sidebar alignment in preview mode', async ({ page }) => {
  const header = (name: string) => page.locator('acorn-surface-header').filter({
    has: page.getByRole('heading', { name, exact: true }),
  });
  await page.goto('/configuration/agents');
  await expect(header('Agent Configuration')).toBeVisible({ timeout: 15_000 });
  const configuration = (await header('Agent Configuration').boundingBox())!;

  await page.goto('/chat');
  await expect(page.getByRole('link', { name: 'Chat', exact: true })).toHaveAttribute('aria-current', 'page');
  await expect(page.getByRole('heading', { name: 'Chats', exact: true })).toBeVisible();
  const chats = (await page.locator('acorn-panel[label="Chats"]').boundingBox())!;
  expect(chats.x).toBe(configuration.x);
  expect(chats.width).toBeCloseTo(configuration.width, 0);
  await expect(page.locator('.acorn-chat-workflow--workspace:visible')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Add to message', exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: /^Model:/ })).toBeVisible();

  const search = page.getByRole('searchbox', { name: 'Search conversations', exact: true });
  const list = page.getByRole('list', { name: 'Conversations', exact: true });
  await expect(search).toHaveJSProperty('placeholder', '');
  const rail = page.locator('acorn-conversation-list');
  await expect(rail.getByText('Search conversations', { exact: true })).toHaveCount(0);
  await expect(rail.locator('acorn-search-input')).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
  const railBackground = await page.locator('acorn-panel[label="Chats"] .frame').evaluate(frame => getComputedStyle(frame).backgroundColor);
  await expect(rail.locator('.toolbar')).toHaveCSS('background-color', railBackground);
  await expect(list.getByRole('button', { name: 'Research with Morgan', exact: true })).toHaveCSS('font-size', '14px');
  const searchIcon = rail.locator('[data-acorn-search-icon]');
  await expect(searchIcon).toBeVisible();
  const iconBounds = (await searchIcon.boundingBox())!;
  await page.mouse.click(iconBounds.x + iconBounds.width / 2, iconBounds.y + iconBounds.height / 2);
  await expect(search).toBeFocused();
  await page.keyboard.insertText('  MORGAN  ');
  const result = list.getByRole('button', { name: 'Research with Morgan', exact: true });
  await expect(list.getByRole('button', { name: 'Delivery review', exact: true })).toHaveCount(0);
  await result.press('Enter');
  await expect(page.getByText('Review the supplied launch notes.', { exact: true })).toBeVisible();
  await search.fill('Project that is absent');
  await expect(page.getByText('No conversations match your search.', { exact: true })).toBeVisible();
  const create = page.locator('acorn-panel[label="Chats"] [slot="actions"]').getByRole('button', { name: 'New conversation', exact: true });
  await expect(create.locator('svg[data-acorn-icon="plus"]')).toBeVisible();
  await expect(page.locator('acorn-panel[data-conversation]').getByRole('button', { name: 'New conversation', exact: true })).toHaveCount(0);
  await expect(page.getByRole('button', { name: /Back to chats|Return to list/ })).toHaveCount(0);
  await create.click();
  await expect(search).toHaveValue('');
  await expect(list.getByRole('button', { name: 'New conversation', exact: true })).toHaveAttribute('aria-current', 'true');
});

for (const [platform, shortcut] of [['MacIntel', 'Meta+J'], ['Win32', 'Control+J']] as const) {
  test(`Chat starts a new conversation with ${shortcut} and retains the previous draft`, async ({ page }) => {
    await page.addInitScript(platform => Object.defineProperty(navigator, 'platform', { get: () => platform }), platform);
    await page.goto('/chat/conversations');
    await editor(page).fill('Follow up on the delivery dates');
    await expect(page.locator(`button[aria-keyshortcuts="${shortcut}"]`)).toHaveAccessibleName('New conversation');
    await page.keyboard.press(shortcut);
    await expect(page.getByRole('heading', { name: 'New conversation', exact: true })).toBeVisible();
    await expect(editor(page)).toBeFocused();
    await expect(editor(page)).toBeEmpty();
    await page.getByRole('list', { name: 'Conversations', exact: true }).getByRole('button', { name: 'Delivery review', exact: true }).click();
    await expect(editor(page)).toHaveText('Follow up on the delivery dates');
  });
}

test.describe('mobile Chats', () => {
  test.use({ viewport: { width: 390, height: 844 }, hasTouch: true });

  test('Back to chats focuses the conversation that was just open', async ({ page }, testInfo) => {
    await page.goto('/chat/conversations');
    const list = page.getByRole('list', { name: 'Conversations', exact: true });
    const search = page.getByRole('searchbox', { name: 'Search conversations', exact: true });
    const back = page.getByRole('button', { name: 'Back to chats', exact: true });
    const create = page.locator('acorn-panel[label="Chats"] [slot="actions"]').getByRole('button', { name: 'New conversation', exact: true });
    await expect(back.locator('svg[data-acorn-icon="arrow-left"]')).toBeVisible();
    await expect(create).toBeHidden();
    await back.tap();
    await expect(create).toBeVisible();
    await expect(list.getByRole('button', { name: 'Delivery review', exact: true })).toBeFocused();

    await search.fill('Morgan');
    const chat = list.getByRole('button', { name: 'Research with Morgan', exact: true });
    await chat.tap();
    await expect(page.getByText('Review the supplied launch notes.', { exact: true })).toBeVisible();
    await back.tap();
    await expect(search).toHaveValue('Morgan');
    await expect(chat).toBeVisible();
    await page.screenshot({ path: testInfo.outputPath('mobile-chat-return-to-list.png') });
    await expect(chat).toBeFocused();

    await page.keyboard.press('Enter');
    await expect(back).toBeVisible();
    await back.press('Enter');
    await expect(chat).toBeFocused();

    await page.keyboard.press('Enter');
    await expect(create).toBeHidden();
    await page.keyboard.press(await page.evaluate(() => navigator.platform.startsWith('Mac') ? 'Meta+J' : 'Control+J'));
    await expect(page.getByRole('heading', { name: 'New conversation', exact: true })).toBeVisible();
    await back.tap();
    await expect(list.getByRole('button', { name: 'New conversation', exact: true })).toBeFocused();
  });
});

test('opening an artifact in a tablet-width Chat renders the native report panel and returns cleanly', async ({ page }) => {
  await page.setViewportSize({ width: 900, height: 800 });
  await page.goto('/chat/conversations');
  const listRow = page.getByRole('list', { name: 'Conversations', exact: true }).getByRole('button', { name: 'Research with Morgan', exact: true });
  await listRow.click();
  await expect(page.getByText('Delivery plan', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Open Delivery plan', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Close artifact', exact: true })).toBeVisible();
  await expect(page.getByText('Inspect the supplied launch notes', { exact: false })).toBeVisible();
  await page.getByRole('button', { name: 'Close artifact', exact: true }).click();
  await expect(editor(page)).toBeVisible();
});

test('compose, attach files through the unified composer, stream tool/agent work, and open the report without service calls', async ({ page }) => {
  const errors: string[] = [], external: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('console', message => { if (message.type() === 'warning' && message.text().startsWith('MessageScroller needs')) errors.push(message.text()); });
  page.on('request', request => { if (/https?:/.test(request.url()) && !['127.0.0.1', 'fonts.googleapis.com', 'fonts.gstatic.com'].includes(new URL(request.url()).hostname)) external.push(request.url()); });
  await page.goto('/chat/conversations');
  await editor(page).waitFor({ state: 'visible', timeout: 15_000 });
  const add = page.getByRole('button', { name: 'Add to message', exact: true });
  await add.click();
  const dialog = await openChatAttachmentUpload(page);
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await expect(add).toBeFocused();
  await add.click();
  await openChatAttachmentUpload(page);
  await dialog.locator('acorn-file-upload').evaluate(area => {
    const transfer = new DataTransfer();
    transfer.items.add(new File(['Review, draft, verify.'], 'notes.txt', { type: 'text/plain' }));
    area.dispatchEvent(new DragEvent('drop', { bubbles: true, dataTransfer: transfer }));
  });
  await expect(dialog).toBeHidden();
  await expect(page.getByText('notes.txt', { exact: true })).toBeVisible();
  await editor(page).fill('Prepare a delivery plan');
  const time = new Date('2026-12-04T13:00:00Z');
  await page.clock.install({ time });
  await page.clock.pauseAt(new Date(time.getTime() + 1000));
  const send = page.getByRole('button', { name: 'Send', exact: true });
  await expect(send).toBeEnabled();
  await send.click({ force: true });
  await expect(page.getByRole('button', { name: 'Stop response', exact: true })).toBeVisible();
  await page.clock.resume();
  await expect(page.locator('acorn-main-agent-turn').first()).toContainText('The delivery plan is ready', { timeout: 10_000 });
  await expect(page.getByRole('button', { name: 'Stop response', exact: true })).toHaveCount(0);
  await expect(page.getByText('Delivery plan', { exact: true }).first()).toBeVisible();
  await page.getByRole('button', { name: 'Open Delivery plan', exact: true }).first().click();
  await expect(page.getByRole('button', { name: 'Close artifact', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Close artifact', exact: true }).click();
  expect(errors).toEqual([]);
  expect(external).toEqual([]);
});

test('stop and conversation switching preserve drafts and per-conversation artifact selection in preview Chat', async ({ page }) => {
  await page.goto('/chat/conversations');
  await editor(page).fill('Review these notes');
  const time = new Date('2026-12-04T13:00:00Z');
  await page.clock.install({ time });
  await page.clock.pauseAt(new Date(time.getTime() + 1000));
  await editor(page).press('Enter');
  const stop = page.getByRole('button', { name: 'Stop response', exact: true });
  await expect(stop).toBeVisible();
  await editor(page).fill('Keep this newer draft');
  await stop.press('Enter');
  await page.clock.resume();
  await expect(page.locator('acorn-main-agent-turn').first()).toContainText('Request stopped');
  await expect(page.getByRole('group', { name: 'Conversation event', exact: true }).filter({ hasText: 'Response stopped.' })).toHaveCount(1);
  const list = page.getByRole('list', { name: 'Conversations', exact: true });
  await list.getByRole('button', { name: 'Research with Morgan', exact: true }).click();
  await editor(page).fill('Morgan draft');
  const openDeliveryPlan = page.getByRole('button', { name: 'Open Delivery plan', exact: true });
  await expect(openDeliveryPlan).toBeVisible();
  await openDeliveryPlan.click();
  await expect(page.getByRole('button', { name: 'Close artifact', exact: true })).toBeVisible();
  await list.getByRole('button', { name: 'Review these notes', exact: true }).click();
  await expect(editor(page)).toHaveText('Keep this newer draft');
  await expect(page.getByRole('button', { name: 'Close artifact', exact: true })).toHaveCount(0);
  await list.getByRole('button', { name: 'Research with Morgan', exact: true }).click();
  await expect(editor(page)).toHaveText('Morgan draft');
  await expect(page.getByRole('button', { name: 'Close artifact', exact: true })).toBeVisible();
});

test('Chat fits narrow dark and enlarged hosts without developer controls and can inspect an artifact', async ({ page }) => {
  await page.goto('/chat/conversations?chat_dev=1');
  await expect(editor(page)).toBeVisible();
  await expect(page.getByText('Replay development controls', { exact: true })).toHaveCount(0);
  await expect(page.getByLabel('Fail the next response')).toHaveCount(0);
  await page.getByRole('list', { name: 'Conversations', exact: true }).getByRole('button', { name: 'Research with Morgan', exact: true }).click();
  await page.setViewportSize({ width: 390, height: 844 });
  await page.evaluate(() => { document.documentElement.dataset.theme = 'dark'; document.documentElement.style.fontSize = '20px'; });
  await expect(editor(page)).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
  await expect(page.getByText('Delivery plan', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Open Delivery plan', exact: true }).click();
  await expect(page.getByRole('button', { name: 'Close artifact', exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Close artifact', exact: true }).click();
  await expect(editor(page)).toBeVisible();
});
