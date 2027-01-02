import { expectFocusFill } from './focus-fill';
import { expect, test } from '@playwright/test';
import { sdkChatApi, savedChatId } from '../fixtures/sdk-chat-api';
import { connectLiveChat, waitForChatComposer } from './chat-live-fixture';

for (const decision of ['approved', 'denied'] as const) {
  test(`saved ${decision} tool request keeps its decision beside Input`, async ({ page, context }) => {
    const wire = sdkChatApi();
    const root = { call_id: 'root-call', root_call_id: 'root-call', call_type: 'agent' };
    const tool = { ...root, call_id: 'calendar', parent_call_id: root.call_id, call_type: 'tool', metadata: { display_name: 'Check calendar' } };
    const args = { calendar: 'Rehearsals' };
    const events = [
      { ...root, type: 'start', content: { role: 'agent' } },
      { ...tool, type: 'start', content: { input: args } },
      { ...root, type: 'approval_required', content: { id: 'review', call_id: tool.call_id, tool_name: 'Check calendar', arguments: args } },
      { ...root, type: 'approval_' + decision, content: { id: 'review' } },
      { ...tool, type: 'end', content: { result: 'Finished' } },
      { ...root, type: 'delta', content: 'Done' },
      { ...root, type: 'end', content: { result: 'Done' } },
    ];
    wire.messages.set(savedChatId, [{
      id: 'saved', role: 'assistant', content: 'Done', status: 'completed', metadata: { root_call_id: root.call_id },
      unifiedEvents: events.map((event, i) => ({ ...event, seq: i + 1 })),
    }]);
    const { close } = await connectLiveChat(context, page, wire);
    try {
      const approved = decision === 'approved';
      const reader = page.locator('acorn-tool-call-reader');
      await page.locator('summary:visible').filter({ hasText: 'Ran 1 step' }).click();
      await expect(reader.getByText(approved ? 'Completed' : 'Skipped', { exact: true })).toBeVisible();
      await reader.locator('summary:visible').first().click();
      const input = reader.locator('[data-tool-section="input"] summary').first();
      const outcome = reader.locator('[slot="input-status"]');
      await expect(outcome).toHaveText(approved ? 'Approved' : 'Declined');
      await expect(outcome).toBeVisible();
      const code = reader.locator('[slot="input"] acorn-code-viewer');
      await expect(code).toBeHidden();
      await expect(reader.locator('[data-tool-section="output"]')).toBeVisible({ visible: approved });
      await input.press('Enter');
      await expect(outcome).toBeVisible();
      await expect(code).toBeVisible();
      await expect(code).toHaveJSProperty('content', JSON.stringify(args, null, 2));
      await expect(reader.locator('acorn-approval-card')).toHaveCount(0);
    } finally {
      await close();
    }
  });
}

test('tool approval and question stay accessible when nested activity is closed', async ({ page, context }, testInfo) => {
  const root = { call_id: 'root-call', root_call_id: 'root-call', call_type: 'agent' };
  const agent = { ...root, call_id: 'called-agent', parent_call_id: root.call_id, call_name: 'Default Sub-Agent', call_type: 'sub_agent' };
  const tool = { ...root, call_id: 'review-tool', parent_call_id: agent.call_id, call_type: 'tool' };
  const ask = { ...tool, call_id: 'question-tool', display_config: { show_in_timeline: false, show_prompt_to_user: true } };
  const start = 'I need your input before continuing.';
  const finish = 'I’ll schedule it for Tuesday.';
  const prompt = 'Which day works?';
  const args = { calendar: 'Rehearsals', headers: { authorization: 'fixture-credential-string' } };
  const trace: Record<string, unknown>[] = [
    { ...root, type: 'start', content: { role: 'agent' } },
    { ...root, type: 'delta', content: start },
    { ...agent, type: 'start', content: { input: 'Find a rehearsal date' } },
    { ...tool, type: 'start', content: { name: 'Check calendar', input: args } },
    { ...tool, type: 'approval_required', content: { id: 'approval-1', tool_name: 'Check calendar', arguments: args } },
    { ...tool, type: 'approval_pending', content: { id: 'approval-1' } },
    { ...tool, type: 'approval_approved', content: { id: 'approval-1' } },
    { ...tool, type: 'end', content: { result: 'Monday and Tuesday available' } },
    { ...ask, type: 'question_required', content: { id: 'question-1', questions: [{
      id: 'day', prompt, options: [{ id: 'mon', label: 'Monday' }, { id: 'tue', label: 'Tuesday' }],
    }] } },
    { ...ask, type: 'question_answered', content: { id: 'question-1', answers: { day: 'tue' } } },
    { ...agent, type: 'end', content: { result: 'Tuesday' } },
    { ...root, type: 'delta', content: finish },
    { ...root, type: 'end', content: { result: start + finish } },
  ].map((event, i) => ({ ...event, seq: i + 1 }));
  const wire = sdkChatApi();
  wire.events(trace);
  wire.saveTimeline(trace);
  wire.answer(start + finish);
  wire.hold(true);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    let approveBody: unknown;
    let answerBody: unknown;
    await page.route('**/api/v1/approvals/approval-1/respond', async route => {
      approveBody = route.request().postDataJSON();
      await route.fulfill({ json: { success: true, approval_id: 'approval-1', message: '', status: 'approved', delivery: 'applied', approver: null } });
      wire.advance();
    });
    await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
    const editor = page.getByRole('textbox', { name: 'Message', exact: true });
    await editor.fill('Find a rehearsal date');
    await editor.press('Enter');
    await wire.streamStarted;
    wire.releaseFirstFrame();
    for (let i = 1; i < 6; i++) wire.advance();
    const turn = page.locator('[data-acorn-workspace-turn-body]').filter({ hasText: start });
    const group = turn.locator('acorn-activity-group [data-acorn-timeline-region="group"]');
    const details = group.locator('details').first();
    const approval = turn.locator(':scope > acorn-approval-card');
    const question = page.locator('acorn-question-interaction');
    await expect(approval).toHaveCount(1);
    await expect(approval.getByText('Check calendar', { exact: true })).toBeVisible();
    await expect(approval.getByText('Rehearsals', { exact: true })).toBeVisible();
    const approvalSurface = approval.getByRole('group', { name: 'Approval required' });
    await expect(approvalSurface).toHaveCSS('background-color', 'rgb(255, 255, 255)');
    await expect(approvalSurface).toHaveCSS('padding', '16px');
    await expect(approval.getByLabel('Complete tool parameters')).toBeHidden();
    await approvalSurface.screenshot({ path: testInfo.outputPath('tool-approval-summary.png') });
    const deny = approval.getByRole('button', { name: 'Deny', exact: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await expect.poll(async () => {
      const card = await approvalSurface.boundingBox();
      const button = await deny.boundingBox();
      return Boolean(card && button && button.y + button.height <= card.y + card.height);
    }).toBe(true);
    await page.setViewportSize({ width: 1280, height: 720 });
    await approval.getByText('View parameters', { exact: true }).click();
    await expect(approval.getByLabel('Complete tool parameters')).toContainText('[REDACTED]');
    await expect(turn).not.toContainText('fixture-credential-string');
    await expect(details).toHaveAttribute('open', '');
    await group.locator('summary').first().press('Space');
    await expect(details).not.toHaveAttribute('open', '');
    await expect(approval.getByRole('button', { name: 'Deny', exact: true })).toBeVisible();
    await approval.getByRole('button', { name: 'Approve', exact: true }).press('Enter');
    await expect(approval.getByRole('heading', { name: 'Approved', exact: true })).toBeVisible();
    expect(approveBody).toMatchObject({ status: 'approved' });
    wire.advance();
    wire.advance();
    await expect(question.getByRole('heading', { name: prompt, exact: true })).toBeVisible();
    await expect(question.getByRole('button', { name: 'Send answer', exact: true })).toBeHidden();
    await expect(question.locator('[data-question-form]')).toHaveCSS('padding', '8px');
    await expect(turn.locator('acorn-question-interaction')).toHaveCount(0);
    const pending = page.getByRole('region', { name: 'Pending questions' });
    await expect(pending.getByRole('heading', { name: prompt, exact: true })).toBeVisible();
    const composer = page.locator('acorn-composer').filter({ has: editor });
    const box = await question.boundingBox();
    const input = await composer.boundingBox();
    expect(box!.x).toBeCloseTo(input!.x, 0);
    expect(box!.width).toBeCloseTo(input!.width, 0);
    expect(input!.y - box!.y - box!.height).toBeCloseTo(8, 0);
    const messages = page.getByRole('region', { name: 'Conversation messages', exact: true });
    const previous = await messages.evaluate(node => {
      const before = node.scrollTop;
      node.scrollTo({ top: before > 0 ? 0 : node.scrollHeight, behavior: 'instant' });
      return before;
    });
    await expect.poll(() => messages.evaluate(node => node.scrollTop)).not.toBe(previous);
    expect((await question.boundingBox())!.y).toBeCloseTo(box!.y, 0);
    await page.screenshot({ path: testInfo.outputPath('compact-question.png') });
    await expect(details).not.toHaveAttribute('open', '');

    const run = wire.runs.get(savedChatId)![0]!;
    const saved = {
      id: 'answer-' + run.message_id, role: 'assistant', content: start,
      metadata: { root_call_id: root.call_id }, request_user_part_id: run.message_id, unifiedEvents: trace.slice(0, 9),
    };
    wire.messages.get(savedChatId)!.push(saved);
    await page.route('**/api/v1/questions/question-1/respond', async route => {
      answerBody = route.request().postDataJSON();
      saved.unifiedEvents = trace;
      saved.content = start + finish;
      wire.conversations.get(savedChatId)!.has_active_generation = false;
      await route.fulfill({ json: { success: true, question_id: 'question-1', status: 'answered', responder: null } });
    });
    await page.reload();
    await expect(pending.getByRole('heading', { name: prompt, exact: true })).toBeVisible();
    await expect(details).not.toHaveAttribute('open', '');
    await question.getByRole('button', { name: 'Tuesday', exact: true }).press('Enter');
    const answered = turn.locator('[data-question-history]').getByText('Question answered', { exact: true });
    const summary = question.locator('[data-question-history] summary');
    const choice = question.getByRole('button', { name: 'Tuesday', exact: true });
    await expect(answered).toBeVisible();
    await expect(page.getByRole('region', { name: 'Pending questions' })).toBeHidden();
    await expect(editor).toBeFocused();
    await expect(choice).toBeHidden();
    await summary.press('Enter');
    await expect(choice).toBeVisible();
    await expect(question.getByRole('button', { name: 'Tuesday', exact: true })).toHaveAttribute('aria-current', 'true');
    expect(answerBody).toEqual({ answers: { day: 'tue' } });
    await expect(turn.getByText(finish, { exact: true })).toBeVisible();
    await page.reload();
    await expect(approval.getByRole('heading', { name: 'Approved', exact: true })).toBeVisible();
    await expect(answered).toBeVisible();
    await expect(choice).toBeHidden();
    const icon = question.locator('[data-question-history] [slot="leading"]');
    await expect(icon).toBeVisible();
    await expect(icon).toHaveAttribute('aria-hidden', 'true');
    await question.screenshot({ path: testInfo.outputPath('collapsed-question-answered.png') });
    await expect(details).not.toHaveAttribute('open', '');
  } finally {
    await close();
  }
});

test('a pending question keeps its card through reconnect and partial completion checkpoints', async ({ page, context }) => {
  const root = { call_id: 'root-call', root_call_id: 'root-call', call_type: 'agent' };
  const tool = { ...root, call_id: 'calendar', parent_call_id: root.call_id, call_type: 'tool' };
  const ask = { ...tool, call_id: 'ask-day', display_config: { show_in_timeline: false } };
  const intro = 'I’ll check the calendar, then ask which day works.';
  const finish = 'Tuesday is confirmed.';
  const replayed = 'I’m checking the date.';
  const preceding = [
    { ...root, type: 'start', seq: 1, content: { role: 'agent' } },
    { ...root, type: 'delta', seq: 2, content: intro },
    { ...tool, type: 'start', seq: 3, content: { name: 'Check calendar' } },
    { ...tool, type: 'end', seq: 4, content: { result: 'Both days work.' } },
  ];
  const request = { ...ask, type: 'question_required', seq: 5, content: { id: 'choose-day', questions: [{
    id: 'day', prompt: 'Which day works?', allow_multiple: true,
    options: [{ id: 'mon', label: 'Monday' }, { id: 'tue', label: 'Tuesday' }],
  }] } };
  const answered = { ...ask, type: 'question_answered', seq: 7, content: { id: 'choose-day', answers: { day: ['tue'] } } };
  const reply = { ...root, type: 'delta', seq: 8, content: finish };
  const final = { ...root, type: 'end', seq: 9, content: { result: intro + finish } };
  const complete = [...preceding, request, answered, reply, final];
  const wire = sdkChatApi();
  wire.events([...preceding, request, { type: 'stream_detached', seq: 6, content: { conversation_id: savedChatId } }]);
  wire.saveTimeline(complete);
  wire.answer(intro + finish);
  wire.hold(true);
  const { close } = await connectLiveChat(context, page, wire);
  let releaseTimeline = () => {};
  try {
    const actionPosts: unknown[] = [];
    await page.route('**/api/v1/questions/choose-day/respond', async route => {
      actionPosts.push(route.request().postDataJSON());
      await route.fulfill({ json: { success: true, question_id: 'choose-day', status: 'answered', responder: null } });
    });
    await waitForChatComposer(page);
    await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
    const editor = page.getByRole('textbox', { name: 'Message', exact: true });
    await editor.fill('Find a day for rehearsal');
    await editor.press('Enter');
    await wire.streamStarted;
    wire.releaseFirstFrame();
    for (let i = 1; i <= preceding.length; i++) wire.advance();
    const turn = page.locator('[data-acorn-workspace-turn-body]').filter({ hasText: intro });
    const card = page.locator('acorn-question-interaction');
    const details = turn.locator('acorn-activity-group [data-acorn-timeline-region="group"] details').first();
    const option = card.getByRole('checkbox', { name: 'Tuesday', exact: true });
    await option.check();
    await expect(details).not.toHaveAttribute('open', '');
    const run = wire.runs.get(savedChatId)![0]!;
    const checkpoint = (events: Record<string, unknown>[], seq: number, active: boolean) => ({
      type: 'conversation_snapshot', conversation_id: savedChatId, seq,
      content: {
        conversation: { ...wire.conversations.get(savedChatId), has_active_generation: active },
        messages: [...wire.messages.get(savedChatId)!, {
          id: 'answer-' + run.message_id, role: 'assistant', content: active ? intro : intro + finish,
          request_user_part_id: run.message_id, metadata: { root_call_id: root.call_id }, unifiedEvents: events,
        }],
        runs: [{ ...run, root_call_id: root.call_id, status: active ? 'waiting_for_user' : 'completed', done: !active }],
        parts: [], markers: [], is_active: active, active_run_ids: active ? [run.id] : [],
        cursor: { max_seq: seq, conversation_replay_version: 1 },
      },
    });
    wire.recovery([
      checkpoint([...preceding, request], 6, true),
      checkpoint([...preceding, request, answered, reply], 10, true),
      checkpoint([...preceding, request, { ...reply, content: replayed }], 11, true),
      checkpoint([...preceding, reply, final], 12, false),
    ], true);
    wire.advance();
    await expect.poll(() => wire.calls.filter(call => call.path.endsWith('/stream')).length).toBe(1);
    await expect(card).toBeVisible();
    await expect(option).toBeChecked();
    await expect(details).not.toHaveAttribute('open', '');
    await expect(page.getByRole('region', { name: 'Pending questions' }).locator('acorn-question-interaction')).toHaveCount(1);
    expect(actionPosts).toHaveLength(0);
    await card.getByRole('button', { name: 'Send answer', exact: true }).click();
    const answeredHistory = card.locator('[data-question-history]').getByText('Question answered', { exact: true });
    await expect(option).toBeHidden();
    await answeredHistory.click();
    const original = await card.elementHandle();
    await expect(option).toBeVisible();
    wire.advanceRecovery();
    await expect(card.locator('[data-question-history]').getByText('Question answered', { exact: true })).toBeVisible();
    await expect(option).toBeVisible();
    await expect(option).toBeChecked();
    await expect(turn.getByText(finish, { exact: true })).toBeVisible();
    expect(await card.evaluate((node, previous) => node === previous, original)).toBe(true);
    wire.advanceRecovery();
    await expect(turn.getByText(replayed, { exact: true })).toBeVisible();
    await expect(card.locator('[data-question-history]').getByText('Question answered', { exact: true })).toBeVisible();
    let notifyTimelineRead = () => {};
    const timelineReadStarted = new Promise<void>(started => { notifyTimelineRead = started; });
    const resume = new Promise<void>(release => { releaseTimeline = release; });
    await page.route(url => url.pathname.endsWith('/conversations/' + savedChatId + '/timeline'), async route => {
      notifyTimelineRead();
      await resume;
      await route.fallback();
    });
    wire.finishRecovery();
    await timelineReadStarted;
    await expect(card.locator('[data-question-history]').getByText('Question answered', { exact: true })).toBeVisible();
    expect(await card.evaluate((node, previous) => node === previous, original)).toBe(true);
    releaseTimeline();
    await expect(page.getByRole('button', { name: 'Stop response', exact: true })).toBeHidden();
    await expect(card.locator('[data-question-history]').getByText('Question answered', { exact: true })).toBeVisible();
    expect(await card.evaluate((node, previous) => node === previous, original)).toBe(true);
    await expect(turn.locator('acorn-question-interaction')).toHaveCount(1);
    await expect(details).not.toHaveAttribute('open', '');
    expect(actionPosts).toEqual([{ answers: { day: ['tue'] } }]);
  } finally {
    releaseTimeline();
    await close();
  }
});

test('an idle chat follows a question answered elsewhere through the resumed reply', async ({ page, context }, info) => {
  const wire = sdkChatApi();
  const changes = wire.watchBackground(savedChatId);
  const replies = wire.followSaved(savedChatId);
  const conversation = wire.conversations.get(savedChatId)!;
  const root = { call_id: 'root', root_call_id: 'root', call_type: 'agent' };
  const prompt = 'Which format should I use?';
  const intro = 'I’ll use CSV for now.';
  const request = {
    id: 'export', tool_name: 'ask_question', wait_for_answer: false, status: 'pending',
    questions: [{ id: 'format', prompt, allow_freeform: true, options: [{ id: 'csv', label: 'CSV' }, { id: 'pdf', label: 'PDF' }] }],
  };
  const messages = [
    { id: 'user', role: 'user', content: 'Export my report.' },
    { id: 'first', role: 'assistant', content: intro, status: 'completed', metadata: { root_call_id: root.call_id },
      unifiedEvents: [
        { ...root, type: 'start', seq: 1, content: { role: 'agent' } },
        { ...root, call_type: 'tool', call_id: 'ask', parent_call_id: root.call_id, type: 'question_required', seq: 2, content: request },
        { ...root, type: 'delta', seq: 3, content: intro },
        { ...root, type: 'end', seq: 4, content: { result: intro } },
      ] },
  ];
  wire.messages.set(savedChatId, messages);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const pending = page.getByRole('region', { name: 'Pending questions' });
    await expect(pending.getByRole('heading', { name: prompt })).toBeVisible();
    const composer = await waitForChatComposer(page);
    await composer.fill('Keep this draft');
    await page.screenshot({ path: info.outputPath('question-open.png') });

    await expect.poll(changes.connected).toBe(1);
    Object.assign(request, { status: 'answered', answers: { format: 'Excel workbook' } });
    Object.assign(conversation, { has_active_generation: true, latest_run_status: 'running' });
    const run = { id: 'resumed', conversation_id: savedChatId, message_id: 'seed', root_call_id: 'reply', status: 'running', done: false };
    wire.runs.set(savedChatId, [run]);
    changes.publish();

    await expect(pending).toBeHidden();
    await expect.poll(replies.connected).toBe(1);
    await expect.poll(changes.connected).toBe(0);
    Object.assign(conversation, { has_active_generation: false, latest_run_status: 'completed' });
    Object.assign(run, { done: true, status: 'completed' });
    const reply = 'I’ll export the report as an Excel workbook.';
    wire.messages.set(savedChatId, [...messages, { id: 'response', role: 'assistant', call_id: 'reply', content: reply, status: 'completed' }]);
    replies.publish();

    await expect(page.getByText(reply, { exact: true })).toBeVisible();
    const history = page.locator('[data-question-history]').getByText('Question answered', { exact: true });
    await history.click();
    await expect(page.getByRole('textbox', { name: /Other response/ })).toHaveValue('Excel workbook');
    await expect(composer).toHaveText('Keep this draft');
    await expect.poll(replies.connected).toBe(0);
    expect(changes.connected()).toBe(0);
    expect(wire.calls.filter(call => call.path.endsWith('/respond'))).toEqual([]);
    await page.screenshot({ path: info.outputPath('question-answered-elsewhere.png') });
  } finally {
    await close();
  }
});

for (const mode of ['preset', 'custom', 'steps'] as const) {
  test(`compact chat question handles ${mode} answers`, async ({ page, context }, testInfo) => {
    const root = { call_id: 'root-call', root_call_id: 'root-call', call_type: 'agent' };
    const tool = { ...root, call_id: 'ask', parent_call_id: root.call_id, call_type: 'tool', display_config: { show_in_timeline: false } };
    const intro = 'I can help plan the rehearsal.';
    const prompt = 'Which of the available venues should we use for our next full-group rehearsal?';
    const followUp = 'What should we tell the group about arriving at the venue?';
    const longChoice = 'Northside Community Centre (the main rehearsal room near the accessible entrance)';
    const questions = [{
      id: 'venue', prompt, allow_freeform: true,
      options: [{ id: 'northside', label: longChoice }, { id: 'studio', label: 'The downtown studio' }],
    }];
    if (mode === 'steps') questions.push({ id: 'arrival', prompt: followUp, allow_freeform: true, options: [] });
    const wire = sdkChatApi();
    wire.events([
      { ...root, type: 'start', seq: 1, content: { role: 'agent' } },
      { ...root, type: 'delta', seq: 2, content: intro },
      { ...tool, type: 'question_required', seq: 3, content: { id: 'venue-details', questions } },
      { ...root, type: 'end', seq: 4, content: { role: 'agent', result: intro } },
    ]);
    wire.hold(true);
    const path = mode === 'custom' ? '/chat/conversations?layout=focused&conversation=' + savedChatId : undefined;
    const { close } = await connectLiveChat(context, page, wire, path);
    let releaseFirstTry = () => {};
    try {
      const responses: unknown[] = [];
      const firstTry = new Promise<void>(resolve => { releaseFirstTry = resolve; });
      await page.route('**/api/v1/questions/venue-details/respond', async route => {
        responses.push(route.request().postDataJSON());
        if (mode === 'preset' && responses.length === 1) {
          await firstTry;
          await route.fulfill({ status: 500, json: { message: 'Service unavailable' } });
          return;
        }
        await route.fulfill({ json: { success: true, question_id: 'venue-details', status: 'answered', responder: null } });
      });
      await waitForChatComposer(page);
      await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
      const editor = page.getByRole('textbox', { name: 'Message', exact: true });
      await editor.fill('Help me plan our next rehearsal');
      await editor.press('Enter');
      await wire.streamStarted;
      wire.releaseFirstFrame();
      wire.advance();
      wire.advance();
      const card = page.locator('acorn-question-interaction');
      await expect(card.getByRole('heading', { name: prompt })).toBeVisible();
      const submit = card.getByRole('button', { name: 'Send answer', exact: true });
      const custom = card.getByRole('textbox', { name: `${prompt}: Other response` });
      const next = card.getByRole('button', { name: 'Next', exact: true });
      if (mode === 'steps') {
        await page.setViewportSize({ width: 390, height: 844 });
        const heading = card.getByRole('heading', { name: prompt });
        await expect.poll(() => heading.evaluate(element => {
          const label = element.closest('[data-question-header-label]');
          const icon = label?.querySelector('svg');
          if (!icon) return false;
          const headingBounds = element.getBoundingClientRect();
          const iconBounds = icon.getBoundingClientRect();
          const lineHeight = Number.parseFloat(getComputedStyle(element).lineHeight);
          const firstLineCenter = headingBounds.top + lineHeight / 2;
          const iconCenter = iconBounds.top + iconBounds.height / 2;
          return headingBounds.height > lineHeight && Math.abs(iconCenter - firstLineCenter) <= 2;
        }), { message: 'the icon stays centered on the first line of the wrapped question' }).toBe(true);
        await expect(card.locator('[data-question-actions]').getByRole('button', { name: 'Next', exact: true })).toBeVisible();
        await card.screenshot({ path: testInfo.outputPath('compact-question-steps-phone.png') });
        const option = card.getByRole('radio', { name: longChoice });
        await option.check();
        await expect(submit).toBeHidden();
        await next.press('Enter');
        const finalHeading = card.getByRole('heading', { name: followUp });
        await expect(finalHeading).toBeVisible();
        await expect(next).toBeHidden();
        await expect(submit).toBeVisible();
        const progress = card.getByRole('progressbar', { name: 'Question progress' });
        await expect(progress).toHaveAttribute('aria-valuetext', '2 of 2');
        const answer = card.getByRole('textbox', { name: followUp, exact: true });
        await page.keyboard.press('Tab');
        await expect(answer).toBeFocused();
        await page.setViewportSize({ width: 1280, height: 800 });
        await expect.poll(async () => {
          const finalBounds = (await finalHeading.boundingBox())!;
          const progressBounds = (await progress.boundingBox())!;
          const headingCenter = finalBounds.y + finalBounds.height / 2;
          const progressCenter = progressBounds.y + progressBounds.height / 2;
          return Math.abs(headingCenter - progressCenter);
        }, { message: 'the progress indicator aligns with the question title on desktop' }).toBeLessThanOrEqual(1);
        await answer.fill('Use the east entrance after 6 pm.');
        await card.getByRole('button', { name: 'Previous question' }).press('Enter');
        await expect(option).toBeChecked();
        await next.click();
        await expect(answer).toHaveValue('Use the east entrance after 6 pm.');
        expect(responses).toHaveLength(0);
        await submit.click();
        await expect.poll(() => responses).toEqual([{ answers: { venue: 'northside', arrival: 'Use the east entrance after 6 pm.' } }]);
      } else if (mode === 'custom') {
        await expect(next).toBeHidden();
        await expect(page.getByRole('list', { name: 'Conversations', exact: true })).toHaveCount(0);
        await expect(page.getByRole('region', { name: 'Pending questions' })).toBeInViewport();
        await page.screenshot({ path: testInfo.outputPath('focused-question.png') });
        await custom.fill('  The library meeting room  ');
        await card.getByRole('button', { name: 'Dismiss questions' }).click();
        await page.getByRole('button', { name: 'Show question', exact: true }).click();
        await expect(custom).toHaveValue('  The library meeting room  ');
        expect(responses).toHaveLength(0);
        await custom.press('Enter');
        await expect.poll(() => responses).toEqual([{ answers: { venue: 'The library meeting room' } }]);
      } else {
        await page.setViewportSize({ width: 390, height: 844 });
        await expect(card.getByRole('heading', { name: prompt })).toBeVisible();
        await expect(page.getByRole('region', { name: 'Pending questions' })).toBeInViewport();
        await page.screenshot({ path: testInfo.outputPath('compact-question-phone.png') });
        await expect.poll(() => card.evaluate(node => node.scrollWidth <= node.clientWidth)).toBe(true);
        const option = card.getByRole('button', { name: longChoice });
        await option.focus();
        await expectFocusFill(option);
        await page.keyboard.press('ArrowDown');
        expect(responses).toHaveLength(0);
        await option.click();
        await expect(card.getByText('Submitting response…', { exact: true })).toBeVisible();
        await expect(option).toBeDisabled();
        await expect(card.getByRole('button', { name: 'Skip', exact: true })).toBeDisabled();
        const bounds = await option.boundingBox();
        await page.mouse.click(bounds!.x + bounds!.width / 2, bounds!.y + bounds!.height / 2);
        await page.keyboard.press('Enter');
        expect(responses).toEqual([{ answers: { venue: 'northside' } }]);
        releaseFirstTry();
        await expect(card.getByText('Couldn’t submit your response.', { exact: true })).toBeVisible();
        await expect(option).toHaveAttribute('aria-current', 'true');
        await option.press('Space');
        await expect.poll(() => responses).toEqual([
          { answers: { venue: 'northside' } },
          { answers: { venue: 'northside' } },
        ]);
      }
      const answeredHistory = card.locator('[data-question-history]').getByText('Question answered', { exact: true });
      await expect(answeredHistory).toBeVisible();
      await expect(card.locator('[data-question-fields]')).toBeHidden();
      if (mode === 'steps') {
        await answeredHistory.click();
        await expect(card.getByRole('radio', { name: longChoice })).toBeChecked();
        await expect(card.getByRole('textbox', { name: followUp, exact: true })).toHaveValue('Use the east entrance after 6 pm.');
        await expect(submit).toBeHidden();
      }
    } finally {
      releaseFirstTry();
      await close();
    }
  });
}

test('a replayed approval keeps its live parameters and both decisions', async ({ page, context }) => {
  const root = { call_id: 'root-call', root_call_id: 'root-call', call_type: 'agent' };
  const tool = { ...root, call_id: 'calendar', parent_call_id: root.call_id, call_type: 'tool', metadata: { display_name: 'Check calendar' } };
  const text = 'Approval is needed to check the calendar.';
  const preceding = [
    { ...root, type: 'start', seq: 1, content: { role: 'agent' } },
    { ...tool, type: 'start', seq: 2, content: { name: 'Check calendar', role: 'tool' } },
  ];
  const request = { ...tool, type: 'approval_required', seq: 3, content: { id: 'check-calendar', tool_name: 'Check calendar' } };
  const resolved = { ...tool, type: 'approval_approved', seq: 5, content: { id: 'check-calendar' } };
  const completedTool = { ...tool, type: 'end', seq: 6, content: { result: 'Finished' } };
  const final = { ...root, type: 'end', seq: 7, content: { result: text } };
  const fullRequest = { ...request, content: { ...request.content, arguments: { calendar: 'Rehearsals' } } };
  const complete = [...preceding, fullRequest, resolved, completedTool, final];
  const wire = sdkChatApi();
  wire.events([...preceding, fullRequest,
    { type: 'stream_detached', seq: 4, content: { conversation_id: savedChatId } }]);
  wire.answer(text);
  wire.saveTimeline(complete);
  wire.hold(true);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const decisions: unknown[] = [];
    await page.route('**/api/v1/approvals/check-calendar/respond', async route => {
      decisions.push(route.request().postDataJSON());
      await route.fulfill({ json: { success: true, approval_id: 'check-calendar', status: 'approved', delivery: 'applied', message: '', approver: null } });
    });
    await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
    const editor = page.getByRole('textbox', { name: 'Message', exact: true });
    await editor.fill('Check the calendar');
    await editor.press('Enter');
    await wire.streamStarted;
    wire.releaseFirstFrame();
    wire.advance();
    wire.advance();
    const turn = page.locator('[data-acorn-workspace-turn-body]').last();
    const card = turn.locator(':scope > acorn-approval-card');
    const approve = card.getByRole('button', { name: 'Approve', exact: true });
    const group = turn.locator('acorn-activity-group [data-acorn-timeline-region="group"]');
    await expect(approve).toBeEnabled();
    await expect(group.locator('details').first()).toHaveAttribute('open', '');
    await group.locator('summary').first().press('Space');
    const run = wire.runs.get(savedChatId)![0]!;
    const checkpoint = (active: boolean) => ({
      type: 'conversation_snapshot', conversation_id: savedChatId, seq: active ? 4 : 7,
      content: {
        conversation: { ...wire.conversations.get(savedChatId), has_active_generation: active },
        messages: [...wire.messages.get(savedChatId)!, {
          id: 'answer-' + run.message_id, role: 'assistant', content: text,
          request_user_part_id: run.message_id, metadata: { root_call_id: root.call_id },
          unifiedEvents: active ? [...preceding, request, { ...root, type: 'delta', seq: 4, content: text }] : complete,
        }],
        runs: [{ ...run, root_call_id: root.call_id, status: active ? 'waiting_for_user' : 'completed', done: !active }],
        parts: [], markers: [], is_active: active, active_run_ids: active ? [run.id] : [],
        cursor: { max_seq: active ? 4 : 7, conversation_replay_version: 1 },
      },
    });
    wire.recovery([checkpoint(true), checkpoint(false)], true);
    wire.advance();
    await expect(turn.getByText(text, { exact: true })).toBeVisible();
    await expect(turn.locator('acorn-approval-card')).toHaveCount(1);
    await expect(group.locator('details').first()).not.toHaveAttribute('open', '');
    await expect(approve).toBeEnabled();
    await expect(card.getByRole('button', { name: 'Deny', exact: true })).toBeEnabled();
    await expect(card.getByText('Rehearsals', { exact: true })).toBeVisible();
    await card.getByText('View parameters', { exact: true }).click();
    await expect(card.getByLabel('Complete tool parameters')).toContainText('Rehearsals');
    await approve.press('Enter');
    await expect.poll(() => decisions).toEqual([{ status: 'approved' }]);
    wire.finishRecovery();
    await expect(card).toHaveCount(0);
    await group.locator('summary').first().press('Space');
    const reader = turn.locator('acorn-tool-call-reader');
    await reader.locator('summary:visible').first().click();
    await expect(reader.locator('[slot="input-status"]')).toHaveText('Approved');
    await expect(reader.locator('[slot="input-status"]')).toBeVisible();
  } finally {
    await close();
  }
});

test('Skip resumes the same turn and restores the skipped question after reload', async ({ page, context }, testInfo) => {
  const root = { call_id: 'root-call', root_call_id: 'root-call', call_type: 'agent' };
  const ask = { ...root, call_id: 'ask-day', parent_call_id: root.call_id, call_type: 'tool', display_config: { show_in_timeline: false } };
  const intro = 'You can choose a rehearsal day.';
  const continued = 'I’ll continue with the date undecided.';
  const trace = [
    { ...root, type: 'start', content: { role: 'agent' } },
    { ...root, type: 'delta', content: intro },
    { ...ask, type: 'question_required', content: { id: 'rehearsal-day', questions: [{
      id: 'day', prompt: 'Which day works?', options: [{ id: 'mon', label: 'Monday' }, { id: 'tue', label: 'Tuesday' }],
    }] } },
    { ...ask, type: 'question_answered', content: { id: 'rehearsal-day', answers: {}, skipped: true, status: 'skipped' } },
    { ...root, type: 'delta', content: continued },
    { ...root, type: 'end', content: { result: intro + continued } },
  ].map((event, i) => ({ ...event, seq: i + 1 }));
  const wire = sdkChatApi();
  wire.answer(intro + continued);
  wire.events(trace);
  wire.saveTimeline(trace);
  wire.hold(true);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const responses: unknown[] = [];
    await page.route('**/api/v1/questions/rehearsal-day/respond', async route => {
      responses.push(route.request().postDataJSON());
      await route.fulfill({ json: { success: true, question_id: 'rehearsal-day', status: 'skipped', responder: null } });
    });
    await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
    const editor = page.getByRole('textbox', { name: 'Message', exact: true });
    await editor.fill('Ask about the rehearsal date');
    await editor.press('Enter');
    await wire.streamStarted;
    wire.releaseFirstFrame();
    wire.advance();
    wire.advance();
    const turn = page.locator('[data-acorn-workspace-turn-body]').filter({ hasText: intro });
    const card = page.locator('acorn-question-interaction');
    const skip = card.getByRole('button', { name: 'Skip', exact: true });
    await expect(skip).toBeEnabled();
    await expect(card.getByRole('button', { name: 'Monday', exact: true })).toBeEnabled();
    await skip.focus();
    await page.keyboard.press('Tab');
    await page.keyboard.press('Shift+Tab');
    await expect(skip).toBeFocused();
    await expectFocusFill(skip);
    await skip.click();
    await expect(card.locator('[data-question-history]').getByText('Question skipped', { exact: true })).toBeVisible();
    await expect(skip).toBeHidden();
    expect(responses).toEqual([{ answers: {} }]);

    const newConversation = page.getByRole('button', { name: 'New conversation', exact: true });
    await newConversation.focus();
    wire.advance();
    wire.advance();
    wire.advance();
    const outcome = turn.locator('[data-question-history]').getByText('Question skipped', { exact: true });
    const choice = card.getByRole('button', { name: 'Monday', exact: true });
    const skipped = async () => {
      await expect(card).toHaveCount(1);
      await expect(outcome).toBeVisible();
      await expect(skip).toBeHidden();
      await expect(choice).toBeHidden();
      await expect(turn.getByText(continued, { exact: true })).toBeVisible();
    };
    await skipped();
    await expect(card.getByRole('status')).toHaveText('Question skipped');
    await expect(newConversation).toBeFocused();
    await card.locator('[data-question-history] summary').press('Space');
    await expect(choice).toBeVisible();
    await expect(choice).toBeDisabled();
    await expect(skip).toBeHidden();
    await expect(page.getByRole('button', { name: 'Stop response', exact: true })).toBeHidden();
    expect(wire.calls.filter(call => call.method === 'POST' && call.path.endsWith('/chat'))).toHaveLength(1);
    await page.reload();
    await skipped();
    await expect(card.locator('[data-question-history] [slot="leading"]')).toBeVisible();
    await card.screenshot({ path: testInfo.outputPath('collapsed-question-skipped.png') });
  } finally {
    await close();
  }
});

for (const kind of ['approval', 'question'] as const) {
  test(`Stop closes a pending ${kind} in the turn and after reload`, async ({ page, context }) => {
    const root = { call_id: 'root-call', root_call_id: 'root-call', call_type: 'agent' };
    const tool = { ...root, call_id: 'pending-tool', parent_call_id: root.call_id, call_type: 'tool' };
    const isApproval = kind === 'approval';
    const intro = 'I’ll wait for your response.';
    const name = isApproval ? 'Check calendar' : 'Ask Question';
    const request = isApproval
      ? { type: 'approval_required', content: { id: 'pending-approval', tool_name: name, arguments: { calendar: 'Rehearsals' } } }
      : { type: 'question_required', content: { id: 'pending-question', questions: [{ id: 'day', prompt: 'Which day works?',
        options: [{ id: 'mon', label: 'Monday' }, { id: 'tue', label: 'Tuesday' }] }] } };
    const pending = [
      { ...root, type: 'start', content: { role: 'agent' } },
      { ...root, type: 'delta', content: intro },
      { ...tool, type: 'start', content: { role: 'tool', name } },
      { ...tool, ...request },
    ].map((event, i) => ({ ...event, seq: i + 1 }));
    const cancelledApproval = { ...tool, type: 'approval_cancelled', seq: 5, content: { id: 'pending-approval' } };
    const terminal = { ...root, type: 'end', seq: 6, content: { result: intro },
      metadata: { execution_status: 'cancelled', terminal_outcome: 'user_stopped' } };
    const wire = sdkChatApi();
    wire.answer(intro);
    wire.saveCancelledTimeline([...pending, ...(isApproval ? [cancelledApproval] : []), terminal]);
    wire.events([...pending, terminal]);
    wire.hold(true);
    wire.cancelPending();
    const { close } = await connectLiveChat(context, page, wire);
    try {
      await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
      const editor = page.getByRole('textbox', { name: 'Message', exact: true });
      await editor.fill('Start an interaction');
      await editor.press('Enter');
      await wire.streamStarted;
      wire.releaseFirstFrame();
      for (let i = 1; i < pending.length; i++) wire.advance();
      const turn = page.locator('[data-acorn-workspace-turn-body]').filter({ hasText: intro });
      const group = turn.locator('acorn-activity-group [data-acorn-timeline-region="group"]');
      const card = isApproval ? turn.locator(':scope > acorn-approval-card') : page.locator('acorn-question-interaction');
      const button = card.getByRole('button', { name: isApproval ? 'Deny' : 'Monday', exact: true });
      const label = isApproval ? card.getByRole('heading', { name: 'Approval unavailable', exact: true })
        : card.locator('[data-question-history]').getByText('Question skipped', { exact: true });
      const stop = page.getByRole('button', { name: 'Stop response', exact: true });
      await expect(button).toBeEnabled();
      await group.locator('summary').first().click();
      await expect(group.locator('details').first()).not.toHaveAttribute('open', '');
      await stop.press('Enter');
      await expect(page.getByRole('button', { name: 'Stopping response…', exact: true })).toBeVisible();
      const closed = async () => {
        await expect(card).toHaveCount(1);
        await expect(label).toBeVisible();
        if (isApproval) {
          await expect(button).toBeHidden();
          await expect(card.getByRole('button', { name: 'Approve', exact: true })).toBeHidden();
        } else {
          await expect(button).toBeHidden();
          await expect(card.getByRole('button', { name: 'Skip', exact: true })).toBeHidden();
        }
      };
      await closed();
      await expect(stop).toBeHidden();
      expect(wire.calls.filter(call => call.method === 'POST' && /\/(approvals|questions)\//.test(call.path))).toHaveLength(0);
      await page.reload();
      await closed();
    } finally {
      await close();
    }
  });
}
