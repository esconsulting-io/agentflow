import { expect, test, type Locator, type Page } from '@playwright/test';
import type { MessageScrollerElement } from '@esconsulting-io/acorn-ui-elements';
import { sdkChatApi, savedChatId } from '../fixtures/sdk-chat-api';
import { connectLiveChat } from './chat-live-fixture';

function expectAtTop(message: Locator) {
  return expect.poll(() => message.evaluate(row => {
    const transcript = row.closest('ol')!;
    const scroller = transcript.closest('acorn-message-scroller')!;
    const viewport = scroller.shadowRoot!.querySelector('[role="region"]')!;
    const padding = parseFloat(getComputedStyle(transcript).paddingBlockStart);
    return Math.abs(row.getBoundingClientRect().top - viewport.getBoundingClientRect().top - padding);
  })).toBeLessThan(2);
}

function holdReply(wire: ReturnType<typeof sdkChatApi>, count: number) {
  wire.messages.set(savedChatId, [
    { id: 'prior-prompt', role: 'user', content: 'What have we completed so far?' },
    { id: 'prior-answer', role: 'assistant', content: Array.from({ length: 32 }, (_, i) =>
      `Completed milestone ${i + 1} is ready for the handoff.`).join('\n\n') },
  ]);
  const lastLine = 'The final milestone is ready for review.';
  const milestones = Array.from({ length: count }, (_, i) => `Milestone ${i + 1} has a dedicated owner and sign-off.`);
  const answer = [...milestones, lastLine].join('\n\n');
  wire.answer(answer);
  wire.events([
    { type: 'delta', call_id: 'root-call', seq: 1, content: answer },
    { type: 'end', call_id: 'root-call', seq: 2, content: { role: 'agent', result: answer } },
  ]);
  wire.hold(true);
  return lastLine;
}

async function deferLayout(page: Page) {
  await page.evaluate(() => {
    const request = window.requestAnimationFrame.bind(window);
    const cancel = window.cancelAnimationFrame.bind(window);
    const callbacks = new Map<number, FrameRequestCallback>();
    let id = 0;
    window.requestAnimationFrame = callback => {
      callbacks.set(--id, callback);
      return id;
    };
    window.cancelAnimationFrame = key => {
      if (key < 0) callbacks.delete(key);
      else cancel(key);
    };
    window.addEventListener('release-chat-layout', () => {
      window.requestAnimationFrame = request;
      window.cancelAnimationFrame = cancel;
      request(time => {
        for (const callback of callbacks.values()) callback(time);
      });
    }, { once: true });
  });
  return (prompt: Locator) => prompt.evaluate(async row => {
    window.dispatchEvent(new Event('release-chat-layout'));
    await new Promise(requestAnimationFrame);
    const viewport = row.closest('acorn-message-scroller')!.shadowRoot!.querySelector('[role="region"]')!;
    return row.getBoundingClientRect().top - viewport.getBoundingClientRect().top;
  });
}

test('sending from older history puts the new prompt at the top and follows a growing reply', async ({ context, page }, info) => {
  const wire = sdkChatApi();
  const firstLine = 'I’ll start with the launch milestones.';
  const details = Array.from({ length: 36 }, (_, i) => `Milestone ${i + 1} has a separate review and sign-off.`).join('\n\n');
  const lastLine = 'The final milestone is ready for review.';
  const answer = `${firstLine}\n\n${details}\n\n${lastLine}`;
  wire.messages.set(savedChatId, [
    { id: 'earlier-prompt', role: 'user', content: 'What should we include in the release plan?' },
    { id: 'earlier-reply', role: 'assistant', content: details },
  ]);
  wire.answer(answer);
  wire.events([
    { type: 'delta', call_id: 'root-call', seq: 1, content: firstLine },
    { type: 'delta', call_id: 'root-call', seq: 2, content: answer.slice(firstLine.length) },
    { type: 'end', call_id: 'root-call', seq: 3, content: { role: 'agent', result: answer } },
  ]);
  wire.hold(true);
  await page.setViewportSize({ width: 1600, height: 900 });
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const transcript = page.locator('acorn-message-scroller:visible');
    const region = transcript.getByRole('region', { name: 'Conversation messages', exact: true });
    const earlierPrompt = transcript.getByText('What should we include in the release plan?', { exact: true });
    await expect(earlierPrompt).toBeVisible();
    await region.press('Home');
    await expect(earlierPrompt).toBeInViewport();

    const prompt = 'Which milestones should we review first?';
    const editor = page.getByRole('textbox', { name: 'Message', exact: true });
    await editor.fill(prompt);
    await editor.press('Enter');
    const submitted = transcript.locator('li[data-scroll-anchor]').filter({ hasText: prompt });
    const turns = page.getByRole('navigation', { name: 'Conversation turns' });
    const submittedTurn = turns.getByRole('button', { name: `Go to turn 2: ${prompt}` });
    await expectAtTop(submitted);
    await expect(submittedTurn).toHaveAttribute('aria-current', 'location');

    await wire.streamStarted;
    wire.advance();
    await expect(transcript.getByText(firstLine, { exact: true })).toBeInViewport();
    await expectAtTop(submitted);
    await expect(editor).toBeFocused();
    await page.screenshot({ path: info.outputPath('sent-message-desktop.png') });

    wire.advance();
    await expect(transcript.getByText(lastLine, { exact: true })).toBeInViewport();
    await region.press('PageUp');
    await expect(transcript.getByText(lastLine, { exact: true })).not.toBeInViewport();
    wire.advance();
    await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeVisible();
    await expect(transcript.getByText(lastLine, { exact: true })).not.toBeInViewport();

    await submittedTurn.click();
    await expect.poll(() => submitted.evaluate(row => {
      const viewport = row.closest('acorn-message-scroller')!.shadowRoot!.querySelector('[role="region"]')!;
      const bounds = viewport.getBoundingClientRect();
      return Math.abs(row.getBoundingClientRect().top - bounds.top - bounds.height * 0.08);
    })).toBeLessThan(2);
    await expect(submittedTurn).toHaveAttribute('aria-current', 'location');
  } finally {
    await close();
  }
});

test('the first prompt starts at the top of a narrow conversation', async ({ context, page }, info) => {
  const wire = sdkChatApi();
  await page.setViewportSize({ width: 390, height: 844 });
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await page.evaluate(() => { document.documentElement.dataset.theme = 'dark'; });
    await page.getByRole('button', { name: 'Back to chats', exact: true }).click();
    await page.getByRole('button', { name: 'New conversation', exact: true }).click();
    const prompt = 'Help me prepare for the launch review.';
    const editor = page.getByRole('textbox', { name: 'Message', exact: true });
    await editor.fill(prompt);
    await page.getByRole('button', { name: 'Send', exact: true }).click();
    const transcript = page.locator('acorn-message-scroller:visible');
    const submitted = transcript.locator('li[data-scroll-anchor]').filter({ hasText: prompt });
    await expect(transcript.getByText('Hello from Core', { exact: true })).toBeInViewport();
    await expectAtTop(submitted);
    await expect(editor).toBeInViewport();
    await page.screenshot({ path: info.outputPath('sent-message-phone.png') });
  } finally {
    await close();
  }
});

test('a reply already overflowing at the first layout hands off after showing the submitted prompt', async ({ context, page }) => {
  const wire = sdkChatApi();
  const lastLine = holdReply(wire, 42);
  await page.setViewportSize({ width: 1440, height: 900 });
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await expect(page.getByText('What have we completed so far?', { exact: true })).toBeVisible();
    const editor = page.getByRole('textbox', { name: 'Message', exact: true });
    const prompt = 'Can you list the remaining launch milestones?';
    await editor.fill(prompt);
    const releaseLayout = await deferLayout(page);
    await editor.press('Enter');
    await wire.streamStarted;
    wire.advance();
    const replyEnd = page.getByText(lastLine, { exact: true });
    await expect(replyEnd).toBeVisible();
    const submitted = page.locator('acorn-message-scroller:visible li[data-scroll-anchor]').filter({ hasText: prompt });
    const firstOffset = await releaseLayout(submitted);
    expect(Math.abs(firstOffset - 24)).toBeLessThan(2);
    await expect(replyEnd).toBeInViewport();
    wire.advance();
    await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeVisible();
  } finally {
    await close();
  }
});

test('a shorter viewport preserves the submitted prompt while the reply is held steady', async ({ context, page }) => {
  const wire = sdkChatApi();
  const lastLine = holdReply(wire, 12);
  await page.setViewportSize({ width: 1440, height: 1000 });
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await expect(page.getByText('What have we completed so far?', { exact: true })).toBeVisible();
    const transcript = page.locator('acorn-message-scroller:visible');
    const editor = page.getByRole('textbox', { name: 'Message', exact: true });
    const prompt = 'Can you list the remaining launch milestones?';
    await editor.fill(prompt);
    await editor.press('Enter');
    const submitted = transcript.locator('li[data-scroll-anchor]').filter({ hasText: prompt });
    await expectAtTop(submitted);
    await wire.streamStarted;
    wire.advance();
    const replyEnd = transcript.getByText(lastLine, { exact: true });
    await expect(replyEnd).toBeInViewport();
    await page.setViewportSize({ width: 1440, height: 420 });
    await page.evaluate(async () => {
      for (let frame = 0; frame < 4; frame++) await new Promise(requestAnimationFrame);
    });
    await expect(replyEnd).not.toBeInViewport();
    await expectAtTop(submitted);
    wire.advance();
    await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeVisible();
  } finally {
    await close();
  }
});

test('removing recent history cannot satisfy a request to show a particular submitted message', async ({ page }) => {
  const path = '/__chat-scroll-anchor';
  await page.route(`**${path}`, route => route.fulfill({
    contentType: 'text/html',
    body: '<main style="height:500px"></main><style>ol{margin:0;padding:24px}li{height:350px}</style>',
  }));
  await page.goto(path);
  const offsets = await page.evaluate(async () => {
    const { registerMessageScroller } = await import('/tests/browser/probes/harness-runtime.ts');
    registerMessageScroller();
    const scroller = document.createElement('acorn-message-scroller') as MessageScrollerElement;
    const list = document.createElement('ol');
    list.innerHTML = `<li id="prior" data-scroll-anchor="prior">How are the launch plans progressing?</li>
      <li id="prior-reply">Design review is complete.</li>
      <li id="recent" data-scroll-anchor="recent">What should we review next?</li>
      <li id="recent-reply">The support handoff is next.</li>`;
    scroller.append(list);
    document.querySelector('main')!.append(scroller);
    const viewport = scroller.shadowRoot!.querySelector<HTMLElement>('[role="region"]')!;
    const settle = async () => {
      for (let frame = 0; frame < 4; frame++) await new Promise(requestAnimationFrame);
    };
    await settle();
    viewport.scrollTop = 100;
    await settle();
    const before = viewport.scrollTop;
    scroller.scrollToNewTurn('submitted');
    list.querySelector('#recent')!.remove();
    list.querySelector('#recent-reply')!.remove();
    await settle();
    return { before, after: viewport.scrollTop };
  });
  expect(offsets).toEqual({ before: 100, after: 100 });
});
