import { expect, test, type Locator } from '@playwright/test';
import { sdkChatApi, savedChatId, uploadedChatFileId } from '../fixtures/sdk-chat-api';
import { sdkMentionsApi } from '../fixtures/sdk-mentions-api';
import { connectLiveChat } from './chat-live-fixture';
import { openChatAttachmentFileChooser } from './upload-dialogs';

function observeTranscript(transcript: Locator) {
  return transcript.evaluateHandle(element => {
    let mutations = 0;
    const observer = new MutationObserver(records => { mutations += records.length; });
    observer.observe(element, { attributes: true, childList: true, characterData: true, subtree: true });
    return {
      stop() {
        mutations += observer.takeRecords().length;
        observer.disconnect();
        return mutations;
      },
    };
  });
}

for (const turns of [20, 60]) {
  test(`typing leaves the transcript untouched with ${turns} saved turns`, async ({ context, page }, testInfo) => {
    if (turns === 60) test.setTimeout(240_000);
    const wire = sdkChatApi();
    const reply = [
      'Here is the release checklist.',
      '## Before rollout',
      '- Check the build output.',
      '- Confirm the rollback steps.',
      '## After rollout',
      '- Check the logs.',
      '- Record the results.',
    ].join('\n');
    wire.messages.set(savedChatId, Array.from({ length: turns }, (_, index) => [
      { id: `prompt-${index}`, role: 'user', content: `What do we need for release ${index}?` },
      { id: `answer-${index}`, role: 'assistant', call_id: `turn-${index}`, status: 'completed', content: reply + `\n\nEnd of reply ${index}` },
    ]).flat());
    const savedAttachments = page.waitForResponse(response => new URL(response.url()).pathname.endsWith('/api/v1/attachments'), { timeout: 0 });
    const { close } = await connectLiveChat(context, page, wire);
    try {
      const composer = page.getByRole('textbox', { name: 'Message', exact: true });
      await expect(composer).toBeVisible({ timeout: turns === 60 ? 150_000 : 45_000 });
      const transcript = page.locator('.acorn-chat-workflow__transcript:visible');
      await expect(transcript.getByText(`End of reply ${turns - 1}`, { exact: true })).toBeVisible({ timeout: 20_000 });
      await (await savedAttachments).finished();
      await composer.fill('Draft ');
      const waitForPaint = () => page.evaluate(() => new Promise<void>(resolve => {
        requestAnimationFrame(() => requestAnimationFrame(() => resolve()));
      }));
      await waitForPaint();
      const observation = await observeTranscript(transcript);
      const start = performance.now();
      const apiCalls = wire.calls.length;
      const typed = 'abcdefghijklmnopqrstuvwxyz';
      await page.keyboard.type(typed);
      await waitForPaint();
      const elapsedMs = Math.round(performance.now() - start);
      const mutations = await observation.evaluate(probe => probe.stop());
      await observation.dispose();
      await testInfo.attach('typing measurements', {
        body: JSON.stringify({ turns, keystrokes: typed.length, elapsedMs, mutations, apiCalls: wire.calls.length - apiCalls }),
        contentType: 'application/json',
      });
      await expect(composer).toHaveText(`Draft ${typed}`);
      await expect(composer).toBeFocused();
      expect(mutations).toBe(0);
    } finally {
      await close();
    }
  });
}

test('a mention keeps the selected agent visible without touching the transcript', async ({ context, page }) => {
  const wire = sdkChatApi();
  wire.enableAttachments();
  const root = wire.base.core.roots[0]!;
  const alternate = {
    ...root, id: '90000000-0000-4000-8000-000000000009', name: 'ResearchAgent',
    display_name: 'Research agent', can_be_chat_root: true,
  };
  wire.base.core.roots.push(alternate);
  const mentions = sdkMentionsApi();
  const chatFetch = wire.fetcher;
  const agentPath = `/api/v1/agents/${alternate.id}/mention-types`;
  wire.fetcher = (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    const mentionPath = url.pathname.indexOf(agentPath);
    if (mentionPath !== -1) {
      url.pathname = '/api/v1/mention-types' + url.pathname.slice(mentionPath + agentPath.length);
      return mentions.fetcher(url, init);
    }
    return chatFetch(input, init);
  };
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const composer = page.getByRole('textbox', { name: 'Message', exact: true });
    const picker = page.getByRole('button', { name: /^Agent:/ });
    const transcript = page.locator('.acorn-chat-workflow__transcript:visible');
    await expect(transcript.getByText('My saved answer', { exact: true })).toBeVisible({ timeout: 20_000 });
    await picker.click();
    await page.getByRole('option', { name: 'Research agent', exact: true }).click();
    await expect(picker).toHaveAccessibleName('Agent: Research agent');
    await composer.fill('Check ');
    const observation = await observeTranscript(transcript);

    await page.keyboard.type('@');
    await expect(page.getByRole('option', { name: /High/ })).toBeVisible();
    await page.keyboard.press('Enter');
    await expect(composer).toHaveText('Check @High');
    await expect(picker).toBeVisible();
    await expect(picker).toHaveAccessibleName('Agent: Research agent');
    await picker.click();
    const coordinator = page.getByRole('option', { name: /SDK Coordinator/ });
    await expect(coordinator).toBeDisabled();
    await expect(coordinator).toContainText('Remove mentions to switch agents.');
    await page.keyboard.press('Escape');

    await composer.fill('Check the priority');
    await expect(picker).toHaveAccessibleName('Agent: Research agent');
    await picker.click();
    await expect(coordinator).toBeEnabled();
    const mutations = await observation.evaluate(probe => probe.stop());
    await observation.dispose();
    expect(mutations).toBe(0);
    await page.keyboard.press('Escape');

    await composer.fill('Check ');
    await composer.press('@');
    await expect(page.getByRole('option', { name: /High/ })).toBeVisible();
    await page.keyboard.press('Enter');
    await expect(composer).toHaveText('Check @High');
    await page.getByRole('button', { name: 'Add to message', exact: true }).click();
    const chooser = await openChatAttachmentFileChooser(page);
    await chooser.setFiles({ name: 'schedule.txt', mimeType: 'text/plain', buffer: Buffer.from('The review is on Monday.') });
    await expect(page.getByRole('button', { name: 'Inspect schedule.txt', exact: true })).toBeVisible();
    await expect(picker).toHaveAccessibleName('Agent: Research agent');
    await picker.click();
    await expect(coordinator).toBeDisabled();
    await expect(coordinator).toContainText('Remove mentions and attachments to switch agents.');
    await page.keyboard.press('Escape');
    const send = page.getByRole('button', { name: 'Send', exact: true });
    await expect(send).toBeEnabled();
    await send.click();
    await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible({ timeout: 15_000 });
    expect(wire.calls.find(call => call.method === 'POST' && call.path.endsWith('/chat'))).toMatchObject({
      path: `/api/v1/agents/${alternate.id}/chat`,
      body: {
        attachment_ids: [uploadedChatFileId],
        context_refs: [expect.objectContaining({ ref_id: 'high', label: 'High' })],
      },
    });
  } finally {
    await close();
  }
});
