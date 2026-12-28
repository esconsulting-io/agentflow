import { evaluationPage } from '../fixtures/core-pages';
import { expect, test, type Page } from '@playwright/test';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat, waitForChatComposer } from './chat-live-fixture';
import type { QuestionSet, SetInput } from '../../src/lib/evaluations/contracts';

const name = 'Support handbook checks';
const question = 'Where is the handover checklist?';
const answer = 'In the support handbook.';
const draftReply = [
  'I drafted a question set for support handover.',
  '```question-set',
  JSON.stringify({ name, questions: [{ turns: [{ question, expected_answer: answer }] }] }),
  '```',
].join('\n');

async function editDraftAnswer(page: Page, answer: string) {
  await page.getByRole('button', { name: 'Edit question 1', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'Edit question 1' });
  await dialog.getByRole('textbox', { name: 'Expected answer', exact: true }).fill(answer);
  await dialog.getByRole('button', { name: 'Update draft question' }).click();
  await expect(dialog).toBeHidden();
}

test('opening a question set artifact keeps the Chats divider in place', async ({ context, page }) => {
  await page.setViewportSize({ width: 1440, height: 950 });
  await page.emulateMedia({ reducedMotion: 'no-preference' });
  const wire = sdkChatApi();
  wire.messages.set(savedChatId, [
    { id: 'draft-request', role: 'user', content: 'Draft a question set for support handover.' },
    { id: 'draft-reply', role: 'assistant', content: draftReply, request_user_part_id: 'draft-request' },
  ]);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const card = page.getByRole('button', { name: 'Open ' + name, exact: true });
    const divider = page.getByRole('separator', { name: 'Chats', exact: true });
    await expect(card).toBeVisible();
    await expect(divider).toBeVisible();
    const workspace = page.locator('acorn-split-layout[primary-label="Chat workspace"]');
    const samples = await workspace.evaluateHandle((element, divider) => {
      const layout = element.shadowRoot!.querySelector('.arrangement')!;
      const start = divider.getBoundingClientRect().x;
      const positions: number[] = [];
      let frame: number;
      const sample = () => {
        positions.push(divider.getBoundingClientRect().x);
        frame = requestAnimationFrame(sample);
      };
      sample();
      return { start, positions, async finish() {
        const companion = layout.querySelector('[data-pane="companion"]')!;
        await Promise.allSettled(companion.getAnimations().map(animation => animation.finished));
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        cancelAnimationFrame(frame);
      } };
    }, await divider.elementHandle());
    await card.click();
    await expect(page.getByRole('button', { name: 'Close artifact', exact: true })).toBeVisible();
    const drift = await samples.evaluate(async ({ start, positions, finish }) => {
      await finish();
      return Math.max(...positions.map(position => Math.abs(position - start)));
    });
    expect(drift, 'maximum movement of the Chats divider in CSS pixels').toBeLessThanOrEqual(1);
  } finally { await close(); }
});

test('narrow draft rows keep their headers and edit icons while long text is truncated', async ({ context, page }, info) => {
  const wire = sdkChatApi();
  const turns = Array.from({ length: 10 }, (_, index) => ({
    question: `Question ${index + 1}. What should the incoming owner do if an urgent ticket reaches its escalation deadline before anyone responds?`,
    expected_answer: 'Contact the on-call lead, update the ticket with the new owner and next action, and confirm the customer has a realistic update time.',
  }));
  const content = 'Here is the escalation draft.\n```question-set\n'
    + JSON.stringify({ name, questions: turns.map(turn => ({ turns: [turn] })) }) + '\n```';
  wire.messages.set(savedChatId, [
    { id: 'escalation-request', role: 'user', content: 'Draft a question set for support escalation.' },
    { id: 'escalation-reply', role: 'assistant', content, request_user_part_id: 'escalation-request' },
  ]);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const viewportWidth = 344;
    await page.setViewportSize({ width: viewportWidth, height: 844 });
    await page.getByRole('button', { name: 'Open ' + name, exact: true }).click();
    const table = page.getByRole('table', { name: 'Question turns' });
    const questionHeader = table.getByRole('columnheader', { name: 'Question', exact: true });
    const answerHeader = table.getByRole('columnheader', { name: 'Expected answer', exact: true });
    await expect(questionHeader).toBeInViewport();
    await expect(answerHeader).toBeInViewport();
    const first = table.getByRole('row').filter({ has: page.getByRole('button', { name: 'Edit question 1', exact: true }) });
    const edit = first.getByRole('button', { name: 'Edit question 1', exact: true });
    await expect(edit.locator('svg')).toBeVisible();
    await expect(edit).toHaveText('');
    expect((await edit.boundingBox())?.width).toBeGreaterThanOrEqual(24);
    const port = page.locator('acorn-data-table.question-draft-table > acorn-table');
    const widths = await port.evaluate(element => ({
      viewport: element.clientWidth,
      content: element.scrollWidth,
      columns: Array.from(element.querySelectorAll('thead th:not([hidden])'), cell => ({
        label: cell.getAttribute('aria-label'), width: cell.getBoundingClientRect().width,
      })),
    }));
    expect(widths.columns[0]?.width).toBeGreaterThanOrEqual(240);
    expect(widths.content).toBeGreaterThan(widths.viewport);
    await edit.scrollIntoViewIfNeeded();
    await expect(edit).toBeInViewport({ ratio: 1 });
    for (const [preview, lines] of [[first.locator('.table-record-name'), 1], [first.locator('.question-answer-preview'), 2]] as const) {
      await expect(preview).toBeVisible();
      const size = await preview.evaluate((element, lines) => ({
        height: element.clientHeight,
        line: Number.parseFloat(getComputedStyle(element).lineHeight),
        overflow: lines === 1 ? element.scrollWidth > element.clientWidth : element.scrollHeight > element.clientHeight,
      }), lines);
      expect(size.height).toBeCloseTo(lines * size.line, 0);
      expect(size.overflow).toBe(true);
    }
    await questionHeader.scrollIntoViewIfNeeded();
    const before = await questionHeader.boundingBox();
    const scroll = await port.evaluate(element => {
      element.scrollTop = element.scrollHeight;
      return {
        top: element.scrollTop, height: element.clientHeight, content: element.scrollHeight,
        maximum: getComputedStyle(element.parentElement!).maxBlockSize, overflow: getComputedStyle(element).overflowY,
      };
    });
    expect(scroll.top, JSON.stringify(scroll)).toBeGreaterThan(0);
    await expect(answerHeader).toBeInViewport();
    expect((await questionHeader.boundingBox())?.y).toBeCloseTo(before!.y, 0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(viewportWidth);
    await page.screenshot({ path: info.outputPath('question-set-sticky-headers.png'), animations: 'disabled' });
    await table.getByRole('button', { name: 'Edit question 10', exact: true }).click();
    const dialog = page.getByRole('dialog', { name: 'Edit question 10' });
    await expect(dialog.getByRole('textbox', { name: 'Question', exact: true })).toHaveValue(turns[9]!.question);
    await expect(dialog.getByRole('textbox', { name: 'Expected answer', exact: true })).toHaveValue(turns[9]!.expected_answer);
  } finally { await close(); }
});

test('assistant question set drafts save once, recover the link and reopen', async ({ context, page }, info) => {
  await page.setViewportSize({ width: 1440, height: 950 });
  const wire = sdkChatApi();
  wire.answer(draftReply);
  const fetch = wire.fetcher;
  let saved: QuestionSet | undefined;
  let rejected = false;
  let supportsKeyedCreate = false;
  let creates = 0;
  let links = 0;
  wire.fetcher = async (input, init) => {
    const pathname = new URL(String(input)).pathname.replace(/^.*\/api\/v1\//, '/api/v1/');
    if (pathname === '/api/v1/evals/environments') return Response.json({ environments: [] });
    if (pathname === '/api/v1/evals/question-sets' && init?.method === 'POST') {
      if (!rejected) {
        rejected = true;
        return Response.json({ detail: 'The draft was rejected' }, { status: 422 });
      }
      creates++;
      const body = JSON.parse(String(init.body)) as SetInput;
      saved = { ...body, id: 'support-checks', source: 'user', owner_user_id: wire.base.identity.user };
      return Response.json(saved, { status: 201 });
    }
    if (pathname === '/api/v1/evals/question-sets') {
      return Response.json({ supports_idempotent_create: supportsKeyedCreate });
    }
    if (pathname === '/api/v1/evals/question-sets/support-checks') return Response.json(saved);
    if (pathname === '/api/v1/conversations/' + savedChatId && init?.method === 'PATCH') {
      links++;
      if (links === 1) return Response.json({ detail: 'Temporary link failure' }, { status: 503 });
      const conversation = wire.conversations.get(savedChatId)!;
      const { metadata } = JSON.parse(String(init.body));
      conversation.metadata = { ...conversation.metadata as object, ...metadata };
    }
    return fetch(input, init);
  };
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const composer = await waitForChatComposer(page);
    await composer.fill('Draft a question set for support handover.');
    await composer.press('Enter');
    await expect.poll(() => wire.calls.find(call => call.method === 'POST' && call.path.endsWith('/chat'))?.body.prompt_blocks)
      .toEqual([expect.objectContaining({ name: expect.stringMatching(/^[a-z_][a-z0-9_]*$/) })]);
    const card = page.getByRole('button', { name: 'Open ' + name, exact: true });
    const openPanel = page.getByRole('button', { name: 'Close artifact', exact: true });
    await card.click();
    const save = page.getByRole('button', { name: 'Save question set', exact: true });
    const questions = page.getByRole('region', { name: 'Questions', exact: true });
    const add = questions.locator('[slot="actions"]').getByRole('button', { name: 'Add question', exact: true });
    const title = page.getByRole('heading', { name: 'Create new question set', exact: true });
    const setName = page.getByRole('textbox', { name: 'Name', exact: true });
    const edit = page.getByRole('button', { name: 'Edit question 1', exact: true });
    const dialog = page.getByRole('dialog', { name: 'Edit question 1' });
    const expected = dialog.getByRole('textbox', { name: 'Expected answer', exact: true });
    await expect(title).toBeVisible();
    await expect(setName).toHaveValue(name);
    expect(await setName.evaluate(input => input.closest('[slot="header-content"]')?.tagName)).toBe('DIV');
    expect(await add.evaluate(button => button.closest('[slot="actions"]')?.tagName)).toBe('ACORN-BUTTON');
    expect(await save.evaluate(button => button.closest('[slot="footer"]')?.tagName)).toBe('DIV');
    await expect(page.getByText(answer, { exact: true })).toBeVisible();
    const search = page.getByRole('searchbox', { name: 'Search questions', exact: true });
    await search.fill('no matching handover turn');
    await expect(page.getByRole('heading', { name: 'No matching questions', exact: true })).toBeVisible();
    await expect(add).toBeVisible();
    await search.fill('');
    await expect(edit).toBeVisible();
    expect(creates).toBe(0);
    await page.screenshot({ path: info.outputPath('question-set-draft.png') });
    await page.setViewportSize({ width: 390, height: 844 });
    await edit.scrollIntoViewIfNeeded();
    await expect(edit).toBeInViewport();
    await expect(setName).toBeInViewport();
    await expect(add).toBeInViewport();
    await expect(save).toBeInViewport();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(390);
    await page.screenshot({ path: info.outputPath('question-set-phone.png') });
    await edit.click();
    await expect(expected).toHaveValue(answer);
    const closeQuestionDialog = dialog.locator('header').getByRole('button', { name: 'Close dialog', exact: true });
    await expect(closeQuestionDialog).toBeInViewport();
    await expect(dialog.locator('footer').getByRole('button')).toHaveCount(1);
    await page.screenshot({ path: info.outputPath('question-set-phone-editor.png'), animations: 'disabled' });
    await closeQuestionDialog.click();
    await expect(edit).toBeFocused();
    await page.setViewportSize({ width: 1440, height: 950 });
    await edit.click();
    await expected.fill('');
    await expect(dialog.getByRole('button', { name: 'Update draft question' })).toBeDisabled();
    await page.screenshot({ path: info.outputPath('question-set-validation.png') });
    await expected.press('Escape');
    const discardQuestion = page.getByRole('alertdialog', { name: 'Discard question edits?', exact: true });
    await expect(discardQuestion).toBeVisible();
    const keepQuestion = discardQuestion.getByRole('button', { name: 'Keep editing', exact: true });
    await expect(keepQuestion).toBeFocused();
    await keepQuestion.click();
    await expect(expected).toHaveValue('');
    await expect(expected).toBeFocused();
    await closeQuestionDialog.click();
    await expect(discardQuestion).toBeVisible();
    await page.screenshot({ path: info.outputPath('question-edit-discard.png'), animations: 'disabled' });
    await discardQuestion.getByRole('button', { name: 'Discard changes', exact: true }).click();
    await expect(edit).toBeFocused();
    await expect(page.getByText(answer, { exact: true })).toBeVisible();
    await add.click();
    const addDialog = page.getByRole('dialog', { name: 'Add question' });
    await addDialog.locator('header').getByRole('button', { name: 'Close dialog', exact: true }).click();
    await expect(add).toBeFocused();
    await add.click();
    await addDialog.getByRole('textbox', { name: 'Question', exact: true }).fill('Who maintains the checklist?');
    await addDialog.getByRole('textbox', { name: 'Expected answer', exact: true }).fill('The support lead.');
    await addDialog.getByRole('button', { name: 'Add follow-up' }).click();
    await addDialog.getByRole('textbox', { name: 'Follow-up 1', exact: true }).fill('How often is it reviewed?');
    await addDialog.getByRole('textbox', { name: 'Expected answer for follow-up 1', exact: true }).fill('Every month.');
    await addDialog.getByRole('button', { name: 'Add question', exact: true }).click();
    await expect(add).toBeFocused();
    await expect(page.getByText('How often is it reviewed?', { exact: true })).toBeVisible();
    await page.getByRole('button', { name: 'Edit question 2, follow-up 1', exact: true }).click();
    const followUpDialog = page.getByRole('dialog', { name: 'Edit question 2' });
    await expect(followUpDialog.getByRole('textbox', { name: 'Follow-up 1', exact: true })).toHaveValue('How often is it reviewed?');
    await followUpDialog.getByRole('button', { name: 'Remove question', exact: true }).click();
    await expect(page.getByText('How often is it reviewed?', { exact: true })).toHaveCount(0);
    await setName.fill('Support handover checklist');
    await openPanel.click();
    const discard = page.getByRole('dialog', { name: 'Discard the changes?' });
    await expect(discard).toBeVisible();
    await page.screenshot({ path: info.outputPath('question-set-discard.png') });
    await discard.getByRole('button', { name: 'Keep editing' }).click();
    await editDraftAnswer(page, 'In the onboarding handbook.');
    await save.click();
    await expect(page.getByText('This connection cannot save generated question sets safely yet. Your edits are still here.')).toBeVisible();
    expect(rejected).toBe(false);
    supportsKeyedCreate = true;
    await save.click();
    await expect(page.getByText('Couldn’t save the question set. Your edits are still here. Try saving again.', { exact: true })).toBeVisible();
    await expect(page.getByText('In the onboarding handbook.', { exact: true })).toBeVisible();
    await save.click();
    const retry = page.getByRole('button', { name: 'Retry link' });
    await expect(retry).toBeVisible();
    await page.screenshot({ path: info.outputPath('question-set-link-recovery.png') });
    await page.reload();
    await card.click();
    await retry.click();
    await expect(retry).toBeHidden();
    await expect(page.getByRole('link', { name: 'Open in Evaluations' })).toHaveAttribute('href', /set=support-checks/);
    await expect(page.getByRole('heading', { name: 'Support handover checklist', exact: true })).toBeVisible();
    expect(creates).toBe(1);
    expect(saved?.questions[0]?.turns[0]?.expected_answer).toBe('In the onboarding handbook.');
    expect(saved?.name).toBe('Support handover checklist');
    await openPanel.click();
    await expect(card).toBeFocused();
    await page.reload();
    await card.click();
    await expect(page.getByRole('link', { name: 'Open in Evaluations' })).toBeVisible();
    await expect(save).toHaveCount(0);
    expect(creates).toBe(1);
  } finally { await close(); }
});

test('a lost create response can be recovered after reload without creating a second set', async ({ context, page }, info) => {
  const wire = sdkChatApi();
  wire.messages.get(savedChatId)!.push(
    { id: 'example-request', role: 'user', content: 'Show an example of the file format.' },
    { id: 'example-reply', role: 'assistant', content: draftReply, request_user_part_id: 'example-request' },
  );
  wire.answer(draftReply);
  const fetch = wire.fetcher;
  let saved: QuestionSet | undefined;
  let creates = 0;
  wire.fetcher = async (input, init) => {
    const pathname = new URL(String(input)).pathname.replace(/^.*\/api\/v1\//, '/api/v1/');
    if (pathname === '/api/v1/evals/question-sets' && init?.method === 'POST') {
      creates++;
      const body = JSON.parse(String(init.body)) as SetInput;
      saved = {
        ...body, id: 'recovered-checks', source: 'user', owner_user_id: wire.base.identity.user,
        created_at: new Date().toISOString(),
      };
      return Response.json({ detail: 'The create response was lost' }, { status: 503 });
    }
    if (pathname === '/api/v1/evals/question-sets') {
      const { json, status } = evaluationPage(new URL(String(input)), 'question_sets', saved ? [saved] : []);
      return Response.json({ ...json, supports_idempotent_create: true }, { status });
    }
    if (pathname === '/api/v1/evals/question-sets/recovered-checks') return Response.json(saved);
    if (pathname === '/api/v1/conversations/' + savedChatId && init?.method === 'PATCH') {
      const conversation = wire.conversations.get(savedChatId)!;
      const { metadata } = JSON.parse(String(init.body));
      conversation.metadata = { ...conversation.metadata as object, ...metadata };
    }
    return fetch(input, init);
  };
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const card = page.getByRole('button', { name: 'Open ' + name, exact: true });
    const composer = await waitForChatComposer(page);
    await expect(page.getByText('I drafted a question set for support handover.', { exact: true })).toBeVisible();
    await expect(card).toHaveCount(0);
    await composer.fill('Draft a question set for support handover.');
    await composer.press('Enter');
    await card.click();
    await editDraftAnswer(page, 'In the revised handbook.');
    await page.getByRole('button', { name: 'Save question set', exact: true }).click();
    const check = page.getByRole('button', { name: 'Check saved state', exact: true });
    await expect(check).toBeVisible();
    await page.reload();
    await card.click();
    await check.click();
    await expect(page.getByText('Found “Support handbook checks” in Evaluations.', { exact: true })).toBeVisible();
    await expect(page.getByText('In the revised handbook.', { exact: true })).toBeVisible();
    await page.screenshot({ path: info.outputPath('chat-question-set-recovered.png') });
    await page.getByRole('button', { name: 'Link saved question set', exact: true }).click();
    await expect(page.getByRole('link', { name: 'Open in Evaluations' })).toHaveAttribute('href', /set=recovered-checks/);
    await expect(page.getByText('In the revised handbook.', { exact: true })).toBeVisible();
    expect(creates).toBe(1);
  } finally { await close(); }
});

test('save rechecks the chat owner and originating reply before creating a set', async ({ context, page }) => {
  const wire = sdkChatApi();
  const messages = [
    { id: 'question-request', role: 'user', content: 'Draft a question set for support handover.' },
    { id: 'question-reply', role: 'assistant', content: draftReply, request_user_part_id: 'question-request' },
  ];
  wire.messages.set(savedChatId, messages);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await page.getByRole('button', { name: 'Open ' + name, exact: true }).click();
    const save = page.getByRole('button', { name: 'Save question set', exact: true });
    await editDraftAnswer(page, 'In the updated handbook.');
    wire.conversations.get(savedChatId)!.access_level = 'viewer';
    await save.click();
    await expect(page.getByText('Only the chat owner can save this question set. Your edits are still here.', { exact: true })).toBeVisible();
    await expect(page.getByText('In the updated handbook.', { exact: true })).toBeVisible();
    wire.conversations.get(savedChatId)!.access_level = 'owner';
    messages.pop();
    await save.click();
    await expect(page.getByText('The assistant reply is no longer available. Your edits are still here.', { exact: true })).toBeVisible();
    expect(wire.calls.filter(call => call.path === '/api/v1/evals/question-sets' && call.method === 'POST')).toHaveLength(0);
  } finally { await close(); }
});

test('two devices send the same create key and a competing edit can open the winning set', async ({ browser, context, page }) => {
  const wire = sdkChatApi();
  wire.conversations.get(savedChatId)!.access_level = null;
  wire.messages.set(savedChatId, [
    { id: 'question-request', role: 'user', content: 'Draft a question set for support handover.' },
    { id: 'question-reply', role: 'assistant', content: draftReply, request_user_part_id: 'question-request' },
  ]);
  const fetch = wire.fetcher;
  const sets = new Map<string, QuestionSet>();
  const keys: (string | null)[] = [];
  const firstArrived = Promise.withResolvers<void>();
  const secondArrived = Promise.withResolvers<void>();
  wire.fetcher = async (input, init) => {
    const pathname = new URL(String(input)).pathname.replace(/^.*\/api\/v1\//, '/api/v1/');
    if (pathname === '/api/v1/evals/question-sets' && init?.method === 'POST') {
      const key = new Headers(init.headers).get('Idempotency-Key');
      keys.push(key);
      const body = JSON.parse(String(init.body)) as SetInput;
      const storageKey = key ?? `unkeyed-${keys.length}`;
      const existing = sets.get(storageKey);
      if (keys.length === 2) secondArrived.resolve();
      if (existing) return Response.json({
        code: 'question_set_idempotency_conflict', message: 'The create key already has a question set.',
        details: { question_set_id: existing.id },
      }, { status: 409 });
      const saved: QuestionSet = { ...body, id: `device-set-${keys.length}`, source: 'user', owner_user_id: wire.base.identity.user };
      sets.set(storageKey, saved);
      if (keys.length === 1) {
        firstArrived.resolve();
        await secondArrived.promise;
      }
      return Response.json(saved, { status: 201 });
    }
    if (pathname === '/api/v1/evals/question-sets') return Response.json({ supports_idempotent_create: true });
    if (pathname.startsWith('/api/v1/evals/question-sets/')) {
      const set = [...sets.values()].find(item => pathname.endsWith('/' + item.id));
      return set ? Response.json(set) : Response.json({ detail: 'Question set was not found' }, { status: 404 });
    }
    if (pathname === '/api/v1/conversations/' + savedChatId && init?.method === 'PATCH') {
      const conversation = wire.conversations.get(savedChatId)!;
      const { metadata } = JSON.parse(String(init.body));
      conversation.metadata = { ...conversation.metadata as object, ...metadata };
    }
    return fetch(input, init);
  };
  const otherDevice = await browser.newContext();
  const otherPage = await otherDevice.newPage();
  const first = await connectLiveChat(context, page, wire);
  const second = await connectLiveChat(otherDevice, otherPage, wire);
  try {
    for (const device of [page, otherPage]) {
      await device.getByRole('button', { name: 'Open ' + name, exact: true }).click();
      await expect(device.getByRole('button', { name: 'Save question set', exact: true })).toBeVisible();
    }
    await editDraftAnswer(otherPage, 'In the competing handbook.');
    await page.getByRole('button', { name: 'Save question set', exact: true }).click();
    await firstArrived.promise;
    await otherPage.getByRole('button', { name: 'Save question set', exact: true }).click();
    const reload = otherPage.getByRole('button', { name: 'Reload saved version', exact: true });
    await expect(reload).toBeVisible();
    await expect(otherPage.getByText('This draft already has a saved question set. Reloading it replaces your edits.', { exact: true })).toBeVisible();
    await expect(otherPage.getByText('In the competing handbook.', { exact: true })).toBeVisible();
    await reload.click();
    for (const device of [page, otherPage]) {
      await expect(device.getByRole('link', { name: 'Open in Evaluations' })).toHaveAttribute('href', /set=device-set-1/);
    }
    expect(keys[0]).toMatch(/^chat-question-set:[0-9a-f]{64}$/);
    expect(keys).toEqual([keys[0], keys[0]]);
    expect(sets.size).toBe(1);
  } finally {
    secondArrived.resolve();
    await Promise.all([first.close(), second.close(), otherDevice.close()]);
  }
});
