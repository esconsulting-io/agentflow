import { expect, test, type Page } from '@playwright/test';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat } from './chat-live-fixture';
import { rootId } from '../fixtures/sdk-agents-api';
import { modelInfo, setCreationModels } from '../fixtures/sdk/create';
import { grantAccessToken } from './auth0-fixture';

const firstPrompt = 'Check the rollout plan.';
const firstReply = 'The rollout has two stages.';
const secondPrompt = 'Who owns the second stage, and when should the rollout team hand it over?';
const secondReply = 'The release team owns it.';
const firstReplyId = '10000000-0000-4000-8000-000000000010';
const firstPromptId = '10000000-0000-4000-8000-000000000011';
const secondPromptId = '10000000-0000-4000-8000-000000000012';
const partsPath = `/api/v1/conversations/${savedChatId}/parts`;
const responseActions = (page: Page) => page.getByRole('group', { name: 'Response actions', exact: true }).first();
const moreResponseActions = (page: Page) => responseActions(page).getByRole('button', { name: 'More response actions', exact: true });
const responseMenu = (page: Page) => page.getByRole('menu', { name: 'More response actions', exact: true });

const chatTest = test.extend<{ wire: ReturnType<typeof sdkChatApi>; viewer: boolean; admin: boolean }>({
  viewer: [false, { option: true }],
  admin: [true, { option: true }],
  wire: async ({ context, page, viewer, admin }, use) => {
    const wire = sdkChatApi();
    wire.base.identity.admin = admin;
    grantAccessToken(context, { scope: admin ? 'agentflow:admin' : 'agentflow:chat' });
    Object.assign(wire.base.core.roots[0]!, { llm_config: { model: 'rollout-model' } });
    setCreationModels(wire.base.core.state, [
      modelInfo('rollout-model', { name: 'Rollout model' }),
      modelInfo('review-model', { name: 'Review model' }),
      { ...modelInfo('openai/gpt-5.4-mini', { name: 'GPT-5.4 Mini' }), provider: 'openai' },
      { ...modelInfo('openrouter/openai/gpt-5.4-mini', { name: 'GPT-5.4 Mini' }), provider: 'openrouter' },
    ]);
    if (viewer) wire.conversations.get(savedChatId)!.access_level = 'viewer';
    wire.messages.set(savedChatId, [
      { id: firstPromptId, role: 'user', content: firstPrompt, timestamp: '2026-11-24T15:00:00Z' },
      { id: firstReplyId, role: 'assistant', content: firstReply, status: 'completed', request_user_part_id: firstPromptId,
        timestamp: Date.parse('2026-11-24T15:00:05Z'), feedback_enabled: true, feedback: viewer ? 'thumbs_up' : null },
      { id: secondPromptId, role: 'user', content: secondPrompt },
      { id: '10000000-0000-4000-8000-000000000013', role: 'assistant', content: secondReply, status: 'completed', request_user_part_id: secondPromptId },
    ]);
    const { close } = await connectLiveChat(context, page, wire);
    try {
      await expect(page.getByText(secondReply, { exact: true })).toBeVisible({ timeout: 15_000 });
      await use(wire);
    } finally {
      await close();
    }
  },
});

chatTest('Compare streams two configured variants in one request and remembers the selected response', async ({ page, wire }) => {
  const original = page.getByText(firstReply, { exact: true });
  await original.hover();
  await moreResponseActions(page).click();
  await responseMenu(page).getByRole('menuitem', { name: 'Compare', exact: true }).click();
  const form = page.getByRole('form', { name: 'Compare response variants' });
  await expect(form.getByRole('combobox', { name: 'Variant 1 model' })).toBeFocused();
  const secondModel = form.getByRole('combobox', { name: 'Variant 2 model' });
  await secondModel.fill('GPT-5.4 Mini');
  const direct = page.getByRole('group', { name: 'OpenAI', exact: true }).getByRole('option', { name: 'GPT-5.4 Mini', exact: true });
  const routed = page.getByRole('group', { name: 'OpenRouter', exact: true }).getByRole('option', { name: 'GPT-5.4 Mini', exact: true });
  await expect(direct).toBeVisible();
  await secondModel.fill('openrouter/openai/gpt-5.4-mini');
  await expect(direct).toHaveCount(0);
  await routed.click();
  await expect(secondModel).toHaveValue('OpenRouter - GPT-5.4 Mini');
  await secondModel.fill('Review model');
  await page.getByRole('option', { name: 'Review model', exact: true }).click();
  await form.getByRole('spinbutton', { name: 'Variant 1 temperature' }).fill('0.2');
  await form.getByRole('spinbutton', { name: 'Variant 2 temperature' }).fill('0.8');
  wire.hold(true);
  await form.getByRole('button', { name: 'Create comparison', exact: true }).click({ timeout: 5_000 });
  await wire.streamStarted;
  expect(sentMessages(wire)).toMatchObject([{
    message: firstPrompt,
    response_variants: [{ temperature: 0.2 }, { model: 'review-model', temperature: 0.8 }],
  }]);
  wire.advance();
  const first = page.getByText('Start with a pilot rollout.', { exact: true });
  const second = page.getByText('Roll out to two regions first.', { exact: true });
  await expect(first).toBeVisible();
  await expect(second).toBeHidden();
  wire.advance();
  await expect(second).toBeHidden();
  wire.advance();
  await expect(second).toBeVisible();
  wire.advance();
  await expect(page.getByText('Recommended', { exact: true })).toBeVisible();
  await expect(page.getByText(firstPrompt, { exact: true })).toHaveCount(2);
  expect(sentMessages(wire)).toHaveLength(1);
  expect(wire.calls.find(call => call.path === '/api/v1/llm/recommend')?.body).toMatchObject({
    user_input: firstPrompt,
    candidates: ['Start with a pilot rollout.', 'Roll out to two regions first.'],
  });

  await page.reload();
  await expect(first).toBeVisible({ timeout: 15_000 });
  await expect(second).toBeVisible();
  await page.getByRole('button', { name: 'Select Review model', exact: true }).click();
  await expect(first).toBeHidden();
  await expect(second).toBeVisible();
  await expect(original).toBeVisible();
  await expect(page.getByText(secondReply, { exact: true })).toBeVisible();
  expect(wire.calls.find(call => call.path.endsWith('/compare/select'))?.body).toEqual({ root_call_id: 'comparison-root-v1' });
  await expect(page.getByRole('button', { name: 'Model: Review model', exact: true })).toBeVisible();
  await page.reload();
  await expect(second).toBeVisible({ timeout: 15_000 });
  await expect(first).toBeHidden();
});

chatTest('Test in Agent Lab opens a seeded experiment for the exact saved reply', async ({ page, wire }) => {
  await page.getByText(firstReply, { exact: true }).hover();
  await moreResponseActions(page).click();
  await responseMenu(page).getByRole('menuitem', { name: 'Test in Agent Lab', exact: true }).click();
  await expect(page).toHaveURL(url => url.pathname === '/lab/experiments' &&
    url.searchParams.get('scopeType') === 'tenant' &&
    url.searchParams.get('source_conversation_id') === savedChatId &&
    url.searchParams.get('source_assistant_part_id') === firstReplyId &&
    url.searchParams.get('source_user_part_id') === firstPromptId &&
    url.searchParams.get('source_agent_id') === rootId);
  const preview = page.getByRole('region', { name: 'Conversation preview', exact: true });
  await expect(preview.getByText(firstPrompt, { exact: true })).toBeVisible();
  await expect(preview.getByText(firstReply, { exact: true })).toBeVisible();
  await expect(page.getByRole('radio', { name: 'Have Lab suggest settings' })).toBeChecked();
  expect(wire.calls.some(call => call.path === '/api/v1/agent-lab/seed' && call.method === 'GET')).toBe(true);
  expect(wire.calls.some(call => call.path === '/api/v1/agent-lab/sessions' && call.method === 'POST')).toBe(false);
});

chatTest.describe('tenant member', () => {
  chatTest.use({ admin: false });
  chatTest('can Compare a reply and has no Test in Agent Lab action', async ({ page, wire }) => {
    await page.getByText(firstReply, { exact: true }).hover();
    await moreResponseActions(page).click();
    await expect(responseMenu(page).getByRole('menuitem', { name: 'Compare', exact: true })).toBeEnabled();
    await expect(responseMenu(page).getByRole('menuitem', { name: 'Test in Agent Lab', exact: true })).toHaveCount(0);
    expect(wire.calls.some(call => call.path === '/api/v1/agent-lab/seed')).toBe(false);
  });
});

function sentMessages(wire: ReturnType<typeof sdkChatApi>) {
  return wire.calls.filter(call => call.method === 'POST' && call.path.endsWith('/chat')).map(call => call.body);
}

chatTest('message actions reserve their own space without shifting messages', async ({ page, wire: _wire }) => {
  const transcript = page.locator('.acorn-chat-workflow__transcript:visible');
  const prompt = transcript.locator('[data-acorn-message-bubble]').first();
  const reply = transcript.locator(':scope > li > acorn-main-agent-turn').first();
  const nextPrompt = transcript.locator('[data-acorn-message-bubble]').nth(1);
  const metadata = transcript.locator('[data-acorn-message-meta]').first();
  const actions = responseActions(page);
  const gap = await transcript.evaluate(node => parseFloat(getComputedStyle(node).rowGap));
  const messageGaps = async () => {
    const [before, response, after] = await Promise.all([prompt, reply, nextPrompt].map(node => node.boundingBox()));
    if (!before || !response || !after) throw new Error('Expected three consecutive chat messages');
    return [Math.round(response.y - before.y - before.height), Math.round(after.y - response.y - response.height)];
  };

  await expect(metadata).toHaveCSS('opacity', '0');
  await expect(actions).toHaveCSS('clip-path', 'inset(50%)');
  const reservedGaps = await messageGaps();
  const toolbarGaps = async () => {
    const [userActions, responseActions, response, after] = await Promise.all(
      [metadata, actions, reply, nextPrompt].map(node => node.boundingBox()),
    );
    if (!userActions || !responseActions || !response || !after) throw new Error('Expected both toolbars and their following messages');
    return [
      Math.round(response.y - userActions.y - userActions.height),
      Math.round(after.y - responseActions.y - responseActions.height),
    ];
  };
  await expect.poll(toolbarGaps).toEqual([gap, gap]);

  await prompt.hover();
  await expect(metadata).toHaveCSS('opacity', '1');
  await expect.poll(messageGaps).toEqual(reservedGaps);
  await reply.getByText(firstReply, { exact: true }).hover();
  await expect(actions).toHaveCSS('clip-path', 'none');
  await expect.poll(messageGaps).toEqual(reservedGaps);

  await page.mouse.move(0, 0);
  await expect(actions).toHaveCSS('clip-path', 'inset(50%)');
  await actions.getByRole('button', { name: 'Copy message', exact: true }).focus();
  await expect(actions).toHaveCSS('clip-path', 'none');
  await expect.poll(messageGaps).toEqual(reservedGaps);
});

chatTest('more response actions fit above the next message and support keyboard use', async ({ page, wire: _wire }) => {
  await page.setViewportSize({ width: 360, height: 840 });
  const more = moreResponseActions(page);
  await page.keyboard.press('Tab');
  await more.focus();
  await expect(more).toHaveCSS('outline-style', 'solid');

  const followingBubble = page.locator('[data-acorn-message-bubble]').filter({ hasText: secondPrompt });
  await expect.poll(async () => {
    const { x, y, color } = await more.evaluate(button => {
      const rect = button.getBoundingClientRect();
      const outline = getComputedStyle(button);
      return {
        x: Math.floor(rect.left + rect.width / 2),
        y: Math.floor(rect.bottom + parseFloat(outline.outlineOffset) + parseFloat(outline.outlineWidth) / 2),
        color: outline.outlineColor,
      };
    });
    const next = await followingBubble.boundingBox();
    if (!next || y >= next.y) return false;

    const sample = await page.screenshot({ clip: { x, y, width: 1, height: 1 }, scale: 'css' });
    return page.evaluate(async ({ pixels, color }) => {
      const image = await createImageBitmap(new Blob([new Uint8Array(pixels)], { type: 'image/png' }));
      const canvas = new OffscreenCanvas(1, 1).getContext('2d')!;
      canvas.drawImage(image, 0, 0);
      const actual = canvas.getImageData(0, 0, 1, 1).data;
      canvas.fillStyle = color;
      canvas.fillRect(0, 0, 1, 1);
      const expected = canvas.getImageData(0, 0, 1, 1).data;
      return actual.every((channel, index) => channel === expected[index]);
    }, { pixels: [...sample], color });
  }, { message: 'A painted focus outline fits above the following message' }).toBe(true);

  await more.press('Enter');
  const menu = responseMenu(page);
  await expect(menu.getByRole('menuitem')).toHaveText(['Test in Agent Lab', 'Compare']);
  await expect(menu).toBeInViewport();
  await page.keyboard.press('Escape');
  await expect(menu).toBeHidden();
  await expect(more).toBeFocused();

  await more.press('ArrowDown');
  await expect(menu).toBeFocused();
  await page.keyboard.press('End');
  await page.keyboard.press('Enter');
  const form = page.getByRole('form', { name: 'Compare response variants' });
  await expect(menu).toBeHidden();
  await expect(form.getByRole('combobox', { name: 'Variant 1 model' })).toBeFocused();
  await form.getByRole('button', { name: 'Cancel', exact: true }).click();
  await expect(form).toBeHidden();
  await expect(more).toBeFocused();
});

chatTest('agent actions appear on hover, copy the reply, and persist a feedback vote', async ({ context, page, wire }) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write']);
  const actions = responseActions(page);
  await expect(actions).toHaveCSS('clip-path', 'inset(50%)');
  await page.getByText(firstReply, { exact: true }).hover();
  const buttons = actions.getByRole('button');
  await expect(buttons).toHaveCount(5);
  await expect(buttons.last()).toHaveAccessibleName('More response actions');
  await expect(actions).toHaveCSS('clip-path', 'none');
  await expect(actions.locator('time')).toHaveAttribute('datetime', '2026-11-24T15:00:05.000Z');
  await actions.getByRole('button', { name: 'Copy message', exact: true }).click();
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(firstReply);

  const up = actions.getByRole('button', { name: 'Thumbs up' });
  const down = actions.getByRole('button', { name: 'Thumbs down' });
  await up.click();
  await expect(up).toHaveAttribute('aria-pressed', 'true');
  await down.click();
  await expect(down).toHaveAttribute('aria-pressed', 'true');
  await down.click();
  await expect(down).toHaveAttribute('aria-pressed', 'false');
  expect(wire.calls.filter(call => call.path === `${partsPath}/${firstReplyId}/feedback`).map(call => call.body)).toEqual([
    { feedback: 'thumbs_up' }, { feedback: 'thumbs_down' }, { feedback: null },
  ]);
});

chatTest('regenerating an earlier agent reply targets its saved prompt and replaces later turns', async ({ page, wire }) => {
  wire.answer('The rollout now has three stages.');
  const draft = page.getByRole('textbox', { name: 'Message', exact: true });
  await draft.fill('Keep this unsent follow-up.');
  await page.getByText(firstReply, { exact: true }).hover();
  const regenerate = responseActions(page).getByRole('button', { name: 'Regenerate response', exact: true });
  await regenerate.click({ timeout: 5_000 });
  const confirmation = page.getByRole('alertdialog', { name: 'Delete later messages?' });
  const cancel = confirmation.getByRole('button', { name: 'Cancel', exact: true });
  await expect.soft(confirmation).toHaveAccessibleDescription('This permanently deletes the selected message and all later messages.');
  await expect.soft(confirmation.getByRole('button')).toHaveCount(2);
  await expect(cancel).toBeFocused();
  await cancel.click();
  await expect(regenerate).toBeFocused();

  await regenerate.press('Enter');
  await expect(cancel).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(confirmation).toBeHidden();
  await expect(regenerate).toBeFocused();
  await expect(page.getByText(secondReply, { exact: true })).toBeVisible();
  await expect(draft).toHaveText('Keep this unsent follow-up.');
  expect(sentMessages(wire)).toHaveLength(0);

  await regenerate.press('Enter');
  await confirmation.getByRole('button', { name: 'Replace reply and delete later messages', exact: true }).click();
  await expect(page.getByText('The rollout now has three stages.', { exact: true })).toBeVisible();
  await expect(page.getByText(firstPrompt, { exact: true })).toHaveCount(1);
  await expect(page.getByText(secondPrompt, { exact: true })).toBeHidden();
  expect(sentMessages(wire)).toMatchObject([{ message: firstPrompt, regenerate_after_user_part_id: firstPromptId }]);
});

chatTest('user actions appear on hover and keyboard focus and can share or replay the prompt', async ({ context, page, wire }) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write']);
  const prompt = page.locator('acorn-user-message-item').filter({ hasText: firstPrompt }).first();
  const metadata = prompt.locator('[data-acorn-message-meta]');
  await expect(metadata).toHaveCSS('opacity', '0');
  await page.getByText(firstPrompt, { exact: true }).hover();
  await expect(metadata).toHaveCSS('opacity', '1');
  await prompt.getByRole('button', { name: 'Share message' }).click({ timeout: 5_000 });
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(firstPrompt);

  await page.getByRole('textbox', { name: 'Message', exact: true }).fill('Keep this unsent draft.');
  await page.mouse.move(0, 0);
  await expect(metadata).toHaveCSS('opacity', '0');
  const replay = prompt.getByRole('button', { name: 'Replay message' });
  await replay.focus();
  await expect(metadata).toHaveCSS('opacity', '1');
  await replay.press('Enter');
  await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
  await expect(page.getByText(firstPrompt, { exact: true })).toHaveCount(2);
  await expect(page.getByRole('textbox', { name: 'Message', exact: true })).toHaveText('Keep this unsent draft.');
  expect(sentMessages(wire)).toMatchObject([{ message: firstPrompt }]);
});

chatTest('deleting a user message confirms the removal and keeps earlier turns', async ({ page, wire }) => {
  const draft = page.getByRole('textbox', { name: 'Message', exact: true });
  await draft.fill('Keep this unsent follow-up.');
  const prompt = page.locator('acorn-user-message-item').filter({ hasText: secondPrompt });
  const deleteMessage = prompt.getByRole('button', { name: 'Delete message', exact: true });
  await page.getByText(secondPrompt, { exact: true }).hover();
  await deleteMessage.click({ timeout: 5_000 });
  const dialog = page.getByRole('alertdialog', { name: 'Delete messages?' });
  const cancel = dialog.getByRole('button', { name: 'Cancel', exact: true });
  await expect(dialog.getByRole('button')).toHaveCount(2);
  await expect(cancel).toBeFocused();
  await cancel.click();
  await expect(deleteMessage).toBeFocused();

  await deleteMessage.press('Enter');
  await expect(cancel).toBeFocused();
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await expect(deleteMessage).toBeFocused();
  await expect(page.getByText(secondReply, { exact: true })).toBeVisible();
  await expect(draft).toHaveText('Keep this unsent follow-up.');
  expect(wire.calls.some(call => call.method === 'DELETE')).toBe(false);

  await deleteMessage.press('Enter');
  await dialog.getByRole('button', { name: 'Delete messages', exact: true }).click();
  await expect(page.getByText(secondReply, { exact: true })).toBeHidden();
  await expect(page.getByText(firstReply, { exact: true })).toBeVisible();
  expect(wire.calls.filter(call => call.method === 'DELETE').map(call => call.path)).toEqual([`${partsPath}/${secondPromptId}`]);
  expect(wire.messages.get(savedChatId)?.map(message => message.id)).toEqual([firstPromptId, firstReplyId]);
});

chatTest.describe('read-only conversation on touch', () => {
  chatTest.use({ viewer: true, hasTouch: true, isMobile: true, viewport: { width: 390, height: 844 } });

  chatTest('shows copy and saved feedback without a hover gesture or write actions', async ({ context, page, wire }) => {
    await context.grantPermissions(['clipboard-read', 'clipboard-write']);
    const actions = responseActions(page);
    await expect(actions).toHaveCSS('clip-path', 'none');
    await expect(actions.getByText('Positive feedback')).toBeVisible();
    await expect(page.getByRole('button', { name: /^(Replay message|Delete message|Thumbs up|Thumbs down|Regenerate response|More response actions)$/ })).toHaveCount(0);
    await actions.getByRole('button', { name: 'Copy message', exact: true }).tap();
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(firstReply);
    expect(wire.calls.some(call => ['PATCH', 'DELETE'].includes(call.method))).toBe(false);
  });
});
