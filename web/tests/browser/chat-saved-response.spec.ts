import { expect, test, type Page } from '@playwright/test';
import { runCancellationPath, savedChatId, sdkChatApi, uploadedChatFileId } from '../fixtures/sdk-chat-api';
import { connectLiveChat } from './chat-live-fixture';
import { openChatAttachmentFileChooser } from './upload-dialogs';

const question = 'Summarize the launch dates and remaining approvals.';
const checkpoint = 'The launch is scheduled for Thursday.';
const answer = checkpoint + ' Product and Support sign-off are still pending.';
const runId = 'saved-launch-run';
const rootCallId = 'saved-launch-root';
const streamPath = '/api/v1/conversations/' + savedChatId + '/stream';
const transcript = (page: Page) => page.getByRole('list', { name: 'Conversation messages', exact: true });
const editor = (page: Page) => page.getByRole('textbox', { name: 'Message', exact: true });
const send = (page: Page) => page.getByRole('button', { name: 'Send', exact: true });
const stop = (page: Page) => page.getByRole('button', { name: 'Stop response', exact: true });
const queue = (page: Page) => page.getByRole('button', { name: /^Queue message/ });

function savedRun(access = 'owner', showPrompt = true, includeTool = false) {
  const wire = sdkChatApi();
  const conversation = wire.conversations.get(savedChatId)!;
  Object.assign(conversation, {
    title: 'Launch readiness',
    access_level: access,
    has_active_generation: true,
    latest_run_status: 'running',
  });
  const prompt = { id: 'saved-launch-question', role: 'user', content: question };
  const reply = { id: 'saved-launch-answer', role: 'assistant', call_id: rootCallId };
  const tool = { call_id: 'saved-launch-calendar', parent_call_id: rootCallId, call_type: 'tool', call_name: 'Check launch calendar' };
  const savedReply = (content: string, status: 'running' | 'completed') => ({
    ...reply, content, status,
    ...(includeTool ? { unifiedEvents: [
      { ...tool, type: 'start', content: { input: { topic: 'launch calendar' } } },
      { ...tool, type: 'end', content: { result: 'Thursday' } },
      { call_id: rootCallId, type: 'delta', content },
    ] } : {}),
  });
  const run = { id: runId, conversation_id: savedChatId, message_id: prompt.id, root_call_id: rootCallId, status: 'running', done: false };
  wire.runs.set(savedChatId, [run]);
  wire.messages.set(savedChatId, showPrompt ? [prompt] : []);
  const stream = wire.followSaved(savedChatId);
  return {
    wire, stream, run, conversation,
    checkpoint() {
      wire.messages.set(savedChatId, [prompt, savedReply(checkpoint, 'running')]);
      stream.publish();
    },
    finish() {
      Object.assign(conversation, { has_active_generation: false, latest_run_status: 'completed' });
      Object.assign(run, { status: 'completed', done: true });
      wire.messages.set(savedChatId, [prompt, savedReply(answer, 'completed')]);
      stream.publish();
    },
  };
}

test('reopening follows saved checkpoints through a reconnect and dispatches a queued follow-up after the reply', async ({ context, page }, info) => {
  const saved = savedRun('owner', true, true);
  const { close } = await connectLiveChat(context, page, saved.wire);
  try {
    await expect(stop(page)).toBeVisible();
    await page.reload();
    await expect(transcript(page).getByText(question, { exact: true })).toBeVisible();
    const working = transcript(page).getByText('Working on it...', { exact: true });
    await expect(working).toBeVisible();
    await expect(stop(page)).toBeVisible();
    await expect(page.getByText('A saved response is still running.', { exact: true })).toHaveCount(0);
    await page.evaluate(async () => { await document.fonts.ready; });
    await page.screenshot({ path: info.outputPath('reopened-running.png'), caret: 'hide' });

    const draft = 'Draft an update for the launch channel.';
    await editor(page).fill(draft);
    await editor(page).press('Enter');
    saved.checkpoint();
    const turn = transcript(page).locator('acorn-main-agent-turn').first();
    await expect(turn.getByText(checkpoint, { exact: true })).toBeVisible();
    const toolGroup = turn.getByText('Ran 1 step', { exact: true }).filter({ visible: true });
    await expect(toolGroup).toBeVisible();
    await expect(turn.getByText('Working on it...', { exact: true })).toBeVisible();
    await expect(turn.getByText('Response in progress…', { exact: true })).toHaveCount(0);
    await expect(working).toHaveCount(1);
    await page.screenshot({ path: info.outputPath('reopened-checkpoint.png'), caret: 'hide' });

    const connections = saved.wire.calls.filter(call => call.path === streamPath).length;
    saved.stream.disconnect();
    await expect.poll(() => saved.wire.calls.filter(call => call.path === streamPath).length).toBeGreaterThan(connections);
    await expect(send(page)).toBeHidden();
    await expect(editor(page)).toBeEmpty();
    await expect(transcript(page).locator('[data-acorn-message-queue]')).toHaveAttribute('title', 'Queued — sending after current response');
    expect(saved.wire.calls.filter(call => call.method === 'POST' && call.path.endsWith('/chat'))).toEqual([]);
    saved.finish();
    await expect(turn.getByText(answer, { exact: true })).toBeVisible();
    await expect(toolGroup).toBeVisible();
    await expect(working).toBeHidden();
    await expect.poll(() => saved.wire.calls.filter(call => call.method === 'POST' && call.path.endsWith('/chat')).map(call => call.body.message)).toEqual([draft]);
    await expect(transcript(page).locator('[data-acorn-message-queue]')).toHaveCount(0);
  } finally {
    await close();
  }
});

test('a queued attachment survives reload and opens from the sent message', async ({ context, page }) => {
  const saved = savedRun();
  saved.wire.enableAttachments();
  const { close } = await connectLiveChat(context, page, saved.wire);
  const filename = 'launch-notes.txt';
  const content = 'Review the launch notes with Support.';
  const queued = transcript(page).locator('[data-acorn-message-queue]');
  try {
    await expect(stop(page)).toBeVisible();
    await page.getByRole('button', { name: 'Add to message', exact: true }).click();
    const chooser = await openChatAttachmentFileChooser(page);
    await chooser.setFiles({ name: filename, mimeType: 'text/plain', buffer: Buffer.from(content) });
    const draft = page.getByRole('button', { name: 'Inspect ' + filename, exact: true });
    await expect(draft).toBeVisible();
    await editor(page).fill('Review the attached update.');
    await queue(page).click();
    await expect(queued).toBeVisible();
    await expect(draft).toBeHidden();
    const settings = await page.evaluate(() => {
      const key = Object.keys(localStorage).find(item => item.startsWith('agentflow:standalone-chat-queue:v1:'));
      return JSON.parse(key ? localStorage.getItem(key) ?? 'null' : 'null')?.settings;
    });
    expect(settings).toMatchObject({ attachmentIds: [uploadedChatFileId] });
    expect(settings).not.toHaveProperty('attachments');

    await page.reload();
    await expect(queued).toBeVisible();
    await expect.poll(saved.stream.connected).toBe(1);
    saved.finish();
    const file = transcript(page).getByRole('button', { name: 'Open ' + filename, exact: true });
    await expect(file).toBeVisible();
    await expect(queued).toHaveCount(0);
    await file.click();
    await expect(page.getByRole('heading', { name: filename, exact: true })).toBeVisible();
    await expect(page.getByText(content, { exact: true })).toBeVisible();
  } finally {
    await close();
  }
});

test('an empty read-only conversation follows the reply with centered progress and no Stop', async ({ context, page }, info) => {
  const saved = savedRun('viewer', false);
  const { close } = await connectLiveChat(context, page, saved.wire);
  try {
    const progress = transcript(page).getByRole('status').filter({ hasText: 'Working on it...' });
    await expect(progress).toBeVisible();
    await expect(progress.locator('acorn-loading-indicator')).toBeVisible();
    await expect(progress.locator('..')).toHaveAttribute('data-centered', '');
    await expect.poll(saved.stream.connected).toBe(1);
    await expect(stop(page)).toBeHidden();
    await page.evaluate(async () => { await document.fonts.ready; });
    await page.screenshot({ path: info.outputPath('reopened-empty.png'), caret: 'hide' });
    saved.finish();
    await expect(transcript(page).getByText(answer, { exact: true })).toBeVisible();
    await expect(progress).toBeHidden();
    await expect(send(page)).toBeDisabled();
    expect(saved.wire.calls.filter(call => call.path.includes('/cancel'))).toEqual([]);
  } finally {
    await close();
  }
});

test('the follow-up draft stays editable after a stream failure and survives reconnection', async ({ context, page }) => {
  const saved = savedRun();
  saved.wire.failures.set('GET ' + streamPath, 503);
  const { close } = await connectLiveChat(context, page, saved.wire);
  try {
    const check = page.getByRole('button', { name: 'Check saved response', exact: true });
    await expect(transcript(page).getByText(question, { exact: true })).toBeVisible();
    const attempts = () => saved.wire.calls.filter(call => call.method === 'GET' && call.path === streamPath).length;
    await expect.poll(attempts, { timeout: 15_000 }).toBe(4);
    await expect(check).toBeVisible();
    const composer = editor(page);
    const draft = 'Keep this draft while the connection is restored.';
    const followUp = ' Include the launch checklist.';
    await composer.fill(draft);
    await expect(queue(page)).toBeEnabled();
    saved.wire.failures.delete('GET ' + streamPath);
    await check.click();
    await expect(page.getByRole('button', { name: 'Send now', exact: true })).toBeVisible();
    await expect(check).toBeHidden();
    await expect.poll(saved.stream.connected).toBe(1);
    await expect(composer).toHaveText(draft);
    await composer.focus();
    await composer.evaluate(node => {
      const text = node.querySelector('p')!.firstChild!;
      node.ownerDocument.getSelection()!.collapse(text, text.textContent!.length);
    });
    await page.keyboard.type(followUp);
    await expect(composer).toHaveText(draft + followUp);
    saved.finish();
    await expect(transcript(page).getByText(answer, { exact: true })).toBeVisible();
    await expect(send(page)).toBeEnabled();
    await expect(composer).toHaveText(draft + followUp);
  } finally {
    await close();
  }
});

test('waiting for input holds the saved reply without a working spinner', async ({ context, page }) => {
  const saved = savedRun();
  Object.assign(saved.conversation, { latest_run_status: 'waiting_for_user', has_active_generation: true });
  saved.run.status = 'waiting_for_user';
  const { close } = await connectLiveChat(context, page, saved.wire);
  try {
    const waiting = transcript(page).getByRole('status').filter({ hasText: 'Waiting for input' });
    await expect(waiting).toBeVisible();
    await expect(waiting.locator('acorn-loading-indicator')).toBeHidden();
    await expect(queue(page)).toBeDisabled();
    await expect.poll(saved.stream.connected).toBe(1);
    saved.finish();
    await expect(transcript(page).getByText(answer, { exact: true })).toBeVisible();
    await expect(waiting).toBeHidden();
  } finally {
    await close();
  }
});

test('switching away detaches the reader and reopening shows the latest saved checkpoint', async ({ context, page }) => {
  const saved = savedRun();
  const { close } = await connectLiveChat(context, page, saved.wire);
  try {
    await expect(stop(page)).toBeVisible();
    await editor(page).fill('Remember to ask about the release checklist.');
    await page.getByRole('button', { name: 'New conversation', exact: true }).click();
    await expect.poll(saved.stream.connected).toBe(0);
    saved.checkpoint();
    await expect(transcript(page).getByText(checkpoint, { exact: true })).toHaveCount(0);
    await page.getByRole('list', { name: 'Conversations', exact: true })
      .getByRole('button', { name: 'Launch readiness', exact: true }).click();
    await expect(transcript(page).getByText(checkpoint, { exact: true })).toBeVisible();
    await expect(editor(page)).toHaveText('Remember to ask about the release checklist.');
    await expect(queue(page)).toBeEnabled();
    await expect(page.getByRole('button', { name: 'Send now', exact: true })).toBeVisible();
    expect(saved.wire.calls.filter(call => call.path.includes('/cancel'))).toEqual([]);
  } finally {
    await close();
  }
});

test('saved background-only activity leaves Send available without a response Stop', async ({ context, page }) => {
  const saved = savedRun();
  saved.conversation.has_active_foreground_generation = false;
  const { close } = await connectLiveChat(context, page, saved.wire);
  try {
    await expect.poll(saved.stream.connected).toBeGreaterThan(0);
    await expect(transcript(page).getByText(question, { exact: true })).toBeVisible();
    await editor(page).fill('Summarize the approvals.');
    await expect(send(page)).toBeEnabled();
    await expect(stop(page)).toBeHidden();
  } finally {
    await close();
  }
});

test('Stop cancels only the run identified by the saved stream', async ({ context, page }) => {
  const saved = savedRun();
  const { wire } = saved;
  wire.runs.get(savedChatId)!.unshift({
    id: 'unrelated-waiting-run', conversation_id: savedChatId, message_id: 'earlier-question',
    status: 'waiting_for_user', done: false,
  });
  const fetcher = wire.fetcher;
  wire.fetcher = async (input, init) => {
    const response = await fetcher(input, init);
    if (new URL(String(input)).pathname===runCancellationPath(runId)) {
      Object.assign(saved.conversation, { latest_run_status: 'cancelled' });
    }
    return response;
  };
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await expect(stop(page)).toBeVisible();
    await editor(page).fill('Ask about the release checklist.');
    await editor(page).press('Enter');
    await stop(page).click();
    await expect(transcript(page).locator('[data-acorn-message-queue]')).toHaveAttribute('title', 'Message saved — use Replay to retry');
    await expect(send(page)).toBeDisabled();
    await expect(transcript(page).getByText('Working on it...', { exact: true })).toBeHidden();
    expect(wire.calls.filter(call => call.path.includes('/cancel')).map(call => call.path))
      .toEqual([runCancellationPath(runId)]);
  } finally {
    await close();
  }
});
