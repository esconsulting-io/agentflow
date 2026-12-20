import { expect, test } from '@playwright/test';
import { sdkChatApi, savedChatId } from '../fixtures/sdk-chat-api';
import { modelInfo, setCreationModels } from '../fixtures/sdk/create';
import { connectLiveChat, waitForChatComposer } from './chat-live-fixture';

const before = 'I’ll check your notes for the launch date.';
const between = 'The notes say Tuesday. I’ll check the calendar too.';
const after = 'The calendar confirms Tuesday at 10 a.m.';
const root = { call_id: 'root-call', root_call_id: 'root-call', call_type: 'agent' };
const tool = (call_id: string, call_name: string) => ({
  call_id, call_name, parent_call_id: root.call_id, root_call_id: root.call_id, call_type: 'tool',
});
const notes = tool('notes-call', 'Read notes');
const calendar = tool('calendar-call', 'Check calendar');
const body = [
  { ...root, type: 'start', content: { role: 'agent' } },
  { ...root, type: 'delta', content: before },
  { ...notes, type: 'start', content: { name: notes.call_name, role: 'tool', input: { topic: 'launch' } } },
  { ...notes, type: 'end', content: { result: 'Tuesday' } },
  { ...root, type: 'delta', content: between },
  { ...calendar, type: 'delta', content: { type: 'tool_progress', phase: 'running', status: 'Checking the calendar' },
    metadata: { content_type: 'tool_progress', display_name: calendar.call_name } },
  { ...calendar, type: 'delta', content: { type: 'tool_progress', phase: 'completed', status: 'Calendar checked' },
    metadata: { content_type: 'tool_progress', display_name: calendar.call_name } },
  { ...root, type: 'refinement', content: { status: 'retrying_empty_response', empty_response_attempt: 1 }, metadata: { show_in_timeline: false } },
  { ...root, type: 'delta', content: after },
  { ...root, type: 'end', content: { role: 'agent', result: before + between + after } },
];
const events = body.map((event, index) => ({ ...event, seq: index + 1 }));
const savedEvents = events.map(event => {
  if (event.call_id === calendar.call_id && typeof event.content === 'object' && 'phase' in event.content) {
    return event.content.phase === 'completed'
      ? { ...event, type: 'end', content: { result: 'Tuesday, 10 a.m.' } }
      : { ...event, type: 'start', content: { input: { topic: 'launch' } } };
  }
  if (event.type !== 'start') return event;
  const content = typeof event.content === 'object' && 'input' in event.content ? { input: event.content.input } : {};
  return { ...event, content, metadata: { display_name: 'call_name' in event ? event.call_name : 'Assistant' } };
});

test('Chat shows collapsible reasoning as it streams and reopens it according to the saved preference', async ({ page, context }, testInfo) => {
  const preferences = { showReasoning: true };
  const wire = sdkChatApi(preferences);
  const directModel = { ...modelInfo('openai/gpt-5.4-nano', { name: 'GPT-5.4 Nano' }), provider: 'openai' };
  setCreationModels(wire.base.core.state, [directModel]);
  Object.assign(wire.base.core.roots[0]!, { llm_config: { model: directModel.id } });
  const child = { ...tool('verify-call', 'Schedule Specialist'), call_type: 'sub_agent' };
  const specialist = { ...wire.base.core.roots[0]!, id: 'c9765a12-040d-43f8-a62f-ca4c868ce087',
    name: 'ScheduleAgent', display_name: child.call_name, can_be_chat_root: false };
  Object.assign(specialist, { icon: 'calendar_days', icon_display: 'calendar_days' });
  wire.base.core.roots.push(specialist);
  const hidden = { ...tool('hidden-call', 'Internal Specialist'), call_type: 'sub_agent' };
  const thought = (call: typeof root, content: string, visible = true) => ({
    ...call, type: 'delta', content, metadata: { content_type: 'reasoning', show_in_timeline: visible },
  });
  const final = 'The launch is Tuesday.';
  const trace = [
    { ...root, type: 'start', content: { role: 'agent' } },
    { ...root, type: 'delta', content: 'I’ll check the calendar.' },
    thought(root, '**Check the dates**\nThe notes list ', false),
    thought(root, '**Tuesday**.', false),
    { ...child, type: 'start', content: { name: child.call_name, role: 'sub_agent' } },
    thought(child, '**Verify the schedule**\nCompare the calendar with the notes.'),
    { ...child, type: 'end', content: { result: 'The calendar confirms Tuesday.' } },
    { ...hidden, type: 'start', metadata: { show_in_timeline: false }, content: { name: hidden.call_name, role: 'sub_agent' } },
    thought(hidden, '**Hidden implementation detail**\nInternal diagnostic.'),
    thought(root, '**Check the timezone**', false),
    { ...root, type: 'delta', content: final },
    { ...root, type: 'end', content: { role: 'agent', result: 'I’ll check the calendar.' + final } },
  ].map((event, index) => ({ ...event, seq: index + 1 }));
  wire.events(trace);
  wire.saveTimeline(trace);
  wire.answer('I’ll check the calendar.' + final);
  wire.hold(true);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const editor = await waitForChatComposer(page);
    await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
    const turn = page.locator('acorn-main-agent-turn').last();
    const step = turn.locator('acorn-reasoning-item').filter({ hasText: 'The notes list' });
    const toggle = step.locator('summary').filter({ hasText: 'Check the dates' });
    const details = step.getByText('The notes list Tuesday.', { exact: true });
    const stop = page.getByRole('button', { name: 'Stop response', exact: true });
    await editor.fill('Verify the launch schedule');
    await editor.press('Enter');
    await wire.streamStarted;
    const requestFor = (message: string) => wire.calls.find(call => call.method === 'POST' && call.path.endsWith('/chat') && call.body.message === message)?.body;
    expect(requestFor('Verify the launch schedule')).toBeDefined();
    expect(requestFor('Verify the launch schedule')).not.toHaveProperty('include_reasoning');
    wire.releaseFirstFrame();
    wire.advance();
    wire.advance();
    await expect(toggle).toBeVisible();
    await expect(toggle).toHaveCSS('font-size', '13px');
    await expect(toggle).toHaveCSS('font-weight', '500');
    await expect(toggle.locator('.chevron-icon')).toHaveCSS('width', '12px');
    await expect(step.locator('acorn-markdown')).toBeHidden();
    await toggle.press('Enter');
    await expect(toggle).toBeFocused();
    wire.advance();
    await expect(details).toBeVisible();
    for (let index = 4; index < trace.length; index++) wire.advance();
    await expect(stop).toBeHidden();
    await expect(details).toBeVisible();
    const rows = turn.locator('[data-acorn-workspace-turn-body] > :is(acorn-assistant-response-item, acorn-reasoning-item, acorn-activity-group)');
    await expect(rows).toHaveText([/I’ll check the calendar\./, /Check the dates/, /Ran 1 step/, /Check the timezone/, /The launch is Tuesday\./]);

    await page.reload();
    await waitForChatComposer(page);
    await expect(toggle).toBeVisible();
    await expect(details).toBeHidden();
    await toggle.press('Space');
    await expect(details).toBeVisible();
    const headingOnly = turn.locator('acorn-reasoning-item').filter({ hasText: 'Check the timezone' });
    await headingOnly.locator('summary').press('Enter');
    await expect(headingOnly.locator('acorn-markdown')).toHaveText('Check the timezone');
    await expect(headingOnly.getByText('No reasoning content was supplied.')).toHaveCount(0);
    await turn.locator('acorn-activity-group summary').first().click();
    const agent = turn.locator('acorn-agent-call');
    await expect(agent.locator('[slot="leading"] use').first()).toHaveAttribute('href', /#calendar$/);
    await agent.locator('acorn-tool-call summary').first().click();
    const childStep = agent.locator('acorn-reasoning-item');
    await childStep.locator('summary').filter({ hasText: 'Verify the schedule' }).click();
    await expect(childStep.getByText('Compare the calendar with the notes.')).toBeVisible();
    await expect(turn.getByText('Hidden implementation detail')).toHaveCount(0);
    await page.screenshot({ path: testInfo.outputPath('chat-reasoning.png') });

    preferences.showReasoning = false;
    await page.reload();
    await waitForChatComposer(page);
    await expect(turn.getByText(final, { exact: true })).toBeVisible();
    await expect(agent.locator('[slot="leading"] use').first()).toHaveAttribute('href', /#calendar$/);
    await expect(turn.locator('acorn-reasoning-item')).toHaveCount(0);
    await editor.fill('Verify again');
    await editor.press('Enter');
    await expect.poll(() => requestFor('Verify again')).toBeDefined();
    expect(requestFor('Verify again')).not.toHaveProperty('include_reasoning');
    wire.releaseFirstFrame();
    wire.advance();
    wire.advance();
    wire.advance();
    await expect(turn.getByText('I’ll check the calendar.', { exact: true })).toBeVisible();
    await expect(stop).toBeVisible();
    await expect(turn.locator('acorn-reasoning-item')).toHaveCount(0);
    for (let index = 4; index < trace.length; index++) wire.advance();
    await expect(stop).toBeHidden();
    await expect(turn.locator('acorn-reasoning-item')).toHaveCount(0);
  } finally {
    await close();
  }
});

test('artifact cards stay at their first marker through streaming and reload', async ({ page, context }) => {
  const report = (id: string, title: string, state = 'complete') =>
    `<artifact-marker type="report" id="${id}" title="${title}" stream_status="${state}" />`;
  const initial = report('art_forecast', 'Launch forecast', 'in_progress');
  const ready = report('art_forecast', 'Launch forecast');
  const details = report('art_notes', 'Calendar notes');
  const intro = 'Here is the launch forecast.';
  const next = 'I’ll confirm the date against the calendar.';
  const summary = 'The calendar confirms the forecast.';
  const closing = 'Tuesday at 10 a.m. is confirmed.';
  const text = (content: string) => ({ ...root, type: 'delta', content });
  const reply = intro + initial + next + summary + details + ready + closing;
  const frames = [
    { ...root, type: 'start', content: { role: 'agent' } },
    text(intro + initial.slice(0, 20)),
    text(initial.slice(20) + next),
    { ...calendar, type: 'start', content: { role: 'tool', name: calendar.call_name, input: 'Launch date' } },
    { ...calendar, type: 'end', content: { result: 'Tuesday' } },
    text(summary + details + ready + closing),
    { ...root, type: 'delta', content: { type: 'artifact_progress', artifact_id: 'art_forecast', artifact_type: 'report', status: 'Saving the report' } },
    { ...root, type: 'end', content: { role: 'agent', result: reply } },
  ].map((event, index) => ({ ...event, seq: index + 1 }));
  const wire = sdkChatApi();
  wire.answer(reply);
  wire.events(frames);
  wire.saveTimeline(frames);
  wire.hold(true);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await waitForChatComposer(page);
    await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
    const editor = page.getByRole('textbox', { name: 'Message', exact: true });
    await editor.fill('Prepare a launch forecast and check it against the calendar.');
    await editor.press('Enter');
    await wire.streamStarted;
    const turn = page.locator('[data-acorn-workspace-turn-body]').filter({ hasText: intro });
    const rows = turn.locator(':scope > :is(acorn-assistant-response-item, acorn-artifact-result-item, acorn-activity-group)');
    const forecast = turn.locator('acorn-artifact-result-item').filter({ hasText: 'Launch forecast' });
    const state = () => forecast.evaluate(card => (card as HTMLElement & { value: { state: string } }).value.state);
    const order = [/Here is the launch forecast\./, /Launch forecast/, /I’ll confirm the date against the calendar\./,
      /Ran 1 step/, /The calendar confirms the forecast\./, /Calendar notes/, /Tuesday at 10 a\.m\. is confirmed\./];

    wire.releaseFirstFrame();
    wire.advance();
    await expect(rows).toHaveText(order.slice(0, 1));
    wire.advance();
    await expect(rows).toHaveText(order.slice(0, 3));
    await expect.poll(state).toBe('partial');
    const firstCard = await forecast.elementHandle();
    wire.advance();
    wire.advance();
    wire.advance();
    wire.advance();
    await expect(rows).toHaveText(order);
    await expect.poll(state).toBe('ready');
    expect(await firstCard?.evaluate(card => card.isConnected)).toBe(true);
    await expect(page.getByRole('button', { name: 'Stop response', exact: true })).toBeVisible();

    wire.advance();
    await expect(page.getByRole('button', { name: 'Stop response', exact: true })).toBeHidden();
    await expect(rows).toHaveText(order);
    await page.reload();
    await expect(rows).toHaveText(order, { timeout: 15_000 });
    await expect(forecast).toHaveCount(1);
    await expect(page.getByRole('button', { name: 'Open Launch forecast', exact: true })).toBeVisible();
  } finally {
    await close();
  }
});

test('saved comparison cards stay in their own response, including an older reference without a marker', async ({ page, context }) => {
  const wire = sdkChatApi();
  const answer = (index: number, content: string) => ({
    id: 'rollout-reply-' + index, role: 'assistant', content, status: 'completed', request_user_part_id: 'rollout-prompt',
    call_id: 'rollout-call-' + index, metadata: { compare_group_id: 'rollout-comparison', variant_index: index },
  });
  wire.messages.set(savedChatId, [
    { id: 'rollout-prompt', role: 'user', content: 'Compare two ways to roll out the pilot.' },
    answer(0, 'Start with one team.<artifact-marker type="report" id="art_pilot" title="Pilot forecast" />Review the results before expanding.'),
    { ...answer(1, 'Start in two regions.'), artifact_refs: [{ artifact_id: 'art_regions', artifact_type: 'report', title: 'Regional forecast' }] },
  ]);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const group = page.locator('acorn-comparison-group');
    const lanes = group.locator('[data-acorn-workspace-turn-body]');
    const rows = (index: number) => lanes.nth(index).locator(':scope > :is(acorn-assistant-response-item, acorn-artifact-result-item)');
    await expect(rows(0)).toHaveText([/Start with one team\./, /Pilot forecast/, /Review the results before expanding\./]);
    await expect(rows(1)).toHaveText([/Start in two regions\./, /Regional forecast/]);
    await expect(page.locator('acorn-artifact-result-item')).toHaveCount(2);
  } finally {
    await close();
  }
});

test('live and saved tool rows keep the actual outcome and omit empty results', async ({ page, context }) => {
  const failure = tool('failed-calculator', 'Failing Calculator');
  const empty = tool('empty-calculator', 'Empty Calculator');
  const start = (call: typeof failure) => ({ ...call, type: 'start', content: { role: 'tool', name: call.call_name, input: { expression: 'example' } } });
  const trace = [
    { ...root, type: 'start', content: { role: 'agent' } },
    start(failure),
    { ...failure, type: 'delta', content: { type: 'tool_progress', status: 'Checking the calculation' } },
    { ...failure, type: 'delta', content: { type: 'tool_progress', phase: 'failed', status: 'Calculator failed' } },
    { ...failure, type: 'end', content: { role: 'tool', success: false, result: null } },
    start(empty),
    { ...empty, type: 'end', content: { role: 'tool', success: true } },
    { ...root, type: 'delta', content: 'The attempted calculation finished.' },
    { ...root, type: 'end', content: { role: 'agent', result: 'The attempted calculation finished.' } },
  ].map((event, index) => ({ ...event, seq: index + 1 }));
  const wire = sdkChatApi();
  wire.answer('The attempted calculation finished.');
  wire.events(trace);
  wire.saveTimeline(trace);
  wire.hold(true);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const editor = await waitForChatComposer(page);
    await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
    await editor.fill('Check the tool statuses');
    await editor.press('Enter');
    await wire.streamStarted;
    wire.releaseFirstFrame();
    const turn = page.locator('acorn-main-agent-turn').last();
    wire.advance();
    const failedCall = turn.locator('acorn-tool-call').filter({ hasText: 'Failing Calculator' });
    const emptyCall = turn.locator('acorn-tool-call').filter({ hasText: 'Empty Calculator' });
    const summary = (call: typeof failedCall) => call.locator('[data-tool-disclosure] summary').first();
    wire.advance();
    await expect(failedCall.getByText('Checking the calculation', { exact: true }).filter({ visible: true })).toBeVisible();
    await expect(failedCall.getByText('Pending', { exact: true }).filter({ visible: true })).toHaveCount(0);
    await expect(page.getByText('Response in progress. You can keep drafting.', { exact: true })).toHaveCount(0);
    const inspect = async (call: typeof failedCall, outcome: string) => {
      await expect(call.getByText(outcome, { exact: true })).toBeVisible();
      await summary(call).click();
      await expect(call.getByText('Input', { exact: true })).toBeVisible();
      await expect(call.getByText('Output', { exact: true }).filter({ visible: true })).toHaveCount(0);
      await expect(call.getByText('No response content.', { exact: true }).filter({ visible: true })).toHaveCount(0);
      await summary(call).click();
    };
    wire.advance();
    const group = turn.locator('acorn-activity-group [data-acorn-timeline-region="group"]').locator('summary').first();
    await expect(group).toContainText('Ran 1 step');
    if (!(await summary(failedCall).isVisible())) await group.click();
    await inspect(failedCall, 'Error');
    await expect(page.getByRole('button', { name: 'Stop response', exact: true })).toBeVisible();
    wire.advance();
    wire.advance();
    wire.advance();
    await inspect(emptyCall, 'Completed');
    wire.advance();
    wire.advance();
    await expect(page.getByRole('button', { name: 'Stop response', exact: true })).toBeHidden();
    await page.reload();
    await group.click();
    const activity = turn.locator('acorn-activity-group [data-acorn-timeline-region="group"]');
    const rail = activity.locator('details > .body').first();
    expect(await rail.evaluate(body => getComputedStyle(body, '::before').content)).toBe('none');
    const steps = activity.locator('acorn-tool-call-reader');
    await expect(steps).toHaveCount(2);
    expect(await steps.evaluateAll(rows => rows.map(row => getComputedStyle(row, '::after').borderInlineStartWidth))).toEqual(['1px', '0px']);
    await inspect(failedCall, 'Error');
    await inspect(emptyCall, 'Completed');
  } finally {
    await close();
  }
});

test('called-agent progress stays live across manual disclosure and settles to the saved agent', async ({ page, context }) => {
  const delegation = 'Delegating chat summary';
  const result = 'The rehearsal is on Monday.';
  const called = { ...tool('summary-call', 'Default Sub-Agent'), call_type: 'sub_agent' };
  const progress = { ...called, type: 'delta', content: { type: 'tool_progress', status: 'Reading the delegated task' } };
  const start = { ...called, type: 'start', content: { name: called.call_name, input: 'Summarize the rehearsal notes' } };
  const finished = { ...called, type: 'end', content: { result } };
  const nestedTool = { ...notes, parent_call_id: called.call_id };
  const nestedProgress = { ...nestedTool, type: 'delta', content: { type: 'tool_progress', status: 'Reading rehearsal notes' } };
  const nestedEnd = { ...nestedTool, type: 'end', content: { result: 'Rehearsal scheduled' } };
  const childReply = { ...called, type: 'delta', content: result };
  const rootReply = { ...root, type: 'delta', content: after };
  const rootEnd = { ...root, type: 'end', content: { role: 'agent', result: delegation + after } };
  const frames = [
    { ...root, type: 'start', content: { role: 'agent' } },
    { ...root, type: 'delta', content: delegation },
    { ...progress, call_type: undefined },
    { ...progress, call_type: undefined, metadata: { role: 'sub_agent' }, content: { ...progress.content, status_label: 'Reading the assignment' } },
    start,
    { ...progress, metadata: { show_in_timeline: false }, content: { ...progress.content, status: 'Preparing the summary' } },
    { ...progress, content: { ...progress.content, status: 'Summarizing the notes' } },
    nestedProgress,
    childReply,
    nestedEnd,
    finished,
    rootReply,
    rootEnd,
  ];
  const numbered = (entries: typeof frames) => entries.map((event, index) => ({ ...event, seq: index + 1 }));
  const wire = sdkChatApi();
  wire.answer(delegation + after);
  wire.saveTimeline(numbered([frames[0]!, frames[1]!, start, nestedProgress, childReply, nestedEnd, finished, rootReply, rootEnd]));
  wire.events(numbered(frames));
  wire.hold(true);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const editor = page.getByRole('textbox', { name: 'Message', exact: true });
    await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
    await editor.fill('Ask the default sub-agent for a summary');
    await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeEnabled();
    const [response] = await Promise.all([
      page.waitForResponse(response => response.request().method() === 'POST' && new URL(response.url()).pathname.endsWith('/chat'), { timeout: 15_000 }),
      editor.press('Enter'),
    ]);
    expect(response.ok()).toBe(true);
    wire.releaseFirstFrame();
    wire.advance();
    await expect(page.getByText(delegation, { exact: true })).toBeVisible();
    const turn = page.locator('[data-acorn-workspace-turn-body]').filter({ hasText: delegation });
    const group = turn.locator('acorn-activity-group').locator('[data-acorn-timeline-region="group"]');
    const agent = turn.locator('acorn-agent-call').locator('acorn-tool-call').first();
    const title = agent.locator(':scope > [slot="_tool-title"]');
    const disclosure = agent.locator('[data-tool-disclosure]').first();
    const summary = disclosure.locator('summary').first();
    const details = disclosure.locator('details').first();

    wire.advance();
    await expect(turn.locator('acorn-tool-call-reader')).toHaveCount(1);
    wire.advance();
    await expect(group.locator('summary').first()).toContainText('Running 1 step');
    await expect(group.locator('details').first()).toHaveAttribute('open', '');
    await expect(turn.locator('acorn-tool-call-reader')).toHaveCount(0);
    await expect(title).toHaveText('Reading the assignment');
    await expect(title).toHaveAttribute('aria-live', 'polite');
    await expect(summary).toBeVisible();
    await expect(details).not.toHaveAttribute('open', '');
    await summary.press('Space');
    await expect(details).toHaveAttribute('open', '');
    wire.advance();
    await expect(agent.getByText('Input', { exact: true })).toBeVisible();
    wire.advance();
    await expect(title).toHaveText('Preparing the summary');
    wire.advance();
    await expect(title).toHaveText('Summarizing the notes');
    await expect(details).toHaveAttribute('open', '');
    wire.advance();
    const toolStatus = agent.locator('acorn-tool-call-reader [data-acorn-activity-status][data-active]');
    await expect(toolStatus).toHaveText('Reading rehearsal notes');
    await expect(toolStatus).toBeVisible();
    await expect(title).toHaveText('Summarizing the notes');
    await summary.click();
    await expect(details).not.toHaveAttribute('open', '');
    await expect(title).toHaveText('Reading rehearsal notes');
    wire.advance();
    await expect(agent.getByText(result, { exact: true })).toBeHidden();
    await expect(details).not.toHaveAttribute('open', '');
    await summary.click();
    await expect(agent.getByText(result, { exact: true })).toBeVisible();
    await editor.focus();
    wire.advance();
    await expect(title).toHaveText('Summarizing the notes');
    wire.advance();
    await expect(title).toHaveText('Default Sub-Agent');
    await expect(title).not.toHaveAttribute('aria-live', 'polite');
    wire.advance();
    wire.advance();
    await expect(page.getByRole('button', { name: 'Stop response', exact: true })).toBeHidden();
    await expect(group.locator('summary').first()).toContainText('Ran 1 step');
    await expect(group.locator('details').first()).not.toHaveAttribute('open', '');
    await group.locator('summary').first().click();
    await expect(details).toHaveAttribute('open', '');
    await expect(agent.getByText(result, { exact: true })).toBeVisible();
    await expect(turn.getByText(after, { exact: true })).toBeVisible();
    await page.reload();
    await group.locator('summary').first().click();
    await expect(title).toHaveText('Default Sub-Agent');
    await expect(details).not.toHaveAttribute('open', '');
    await summary.click();
    await expect(agent.getByText(result, { exact: true })).toBeVisible();
  } finally {
    await close();
  }
});

for (const expanded of [false, true]) {
  test(`reconnecting to an active sub-agent retains its live status and ${expanded ? 'open' : 'closed'} disclosure`, async ({ page, context }) => {
    const delegation = 'I’ll ask the Default Sub-Agent for a summary.';
    const result = 'The rehearsal is on Monday.';
    const called = { ...tool('reconnect-summary', 'Default Sub-Agent'), call_type: 'sub_agent' };
    const progress = (status: string, seq: number) => ({ ...called, type: 'delta', seq, content: { type: 'tool_progress', status } });
    const preceding = [
      { ...root, type: 'start', seq: 1, content: { role: 'agent' } },
      { ...root, type: 'delta', seq: 2, content: delegation },
      { ...notes, type: 'start', seq: 3, content: { name: notes.call_name, role: 'tool' } },
      { ...notes, type: 'end', seq: 4, content: { result: 'Notes loaded' } },
    ];
    const start = { ...called, type: 'start', seq: 5, content: { input: 'Recovered rehearsal notes' } };
    const settled = [
      ...preceding, start, { ...called, type: 'end', seq: 12, content: { result } },
      { ...root, type: 'delta', seq: 13, content: after },
      { ...root, type: 'end', seq: 14, content: { role: 'agent', result: delegation + after } },
    ];
    const wire = sdkChatApi();
    wire.answer(delegation + after);
    wire.saveTimeline(settled);
    wire.events([...preceding, progress('Reading the task', 7),
      { type: 'stream_detached', seq: 8, content: { conversation_id: savedChatId } },
    ]);
    wire.hold(true);
    const { close } = await connectLiveChat(context, page, wire);
    try {
      await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
      const editor = page.getByRole('textbox', { name: 'Message', exact: true });
      await editor.fill('Delegate the rehearsal notes');
      await editor.press('Enter');
      await wire.streamStarted;
      wire.releaseFirstFrame();
      for (let frame = 0; frame < preceding.length; frame++) wire.advance();
      const turn = page.locator('[data-acorn-workspace-turn-body]').filter({ hasText: delegation });
      const group = turn.locator('acorn-activity-group').locator('[data-acorn-timeline-region="group"]');
      const row = turn.locator('acorn-agent-call').locator('acorn-tool-call');
      const title = row.locator('[slot="_tool-title"]');
      const disclosure = row.locator('[data-tool-disclosure]');
      const summary = disclosure.locator('summary').first();
      const details = disclosure.locator('details').first();
      const state = async (status: string) => {
        await expect(title).toHaveText(status);
        await expect(title).toHaveAttribute('aria-live', 'polite');
        await expect(group.locator('summary').first()).toContainText('Running 2 steps');
        if (expanded) await expect(details).toHaveAttribute('open', '');
        else await expect(details).not.toHaveAttribute('open', '');
        await expect(summary).toBeFocused();
      };
      await expect(title).toHaveText('Reading the task');
      await summary.press('Space');
      if (!expanded) await summary.press('Space');
      await state('Reading the task');
      const run = wire.runs.get(savedChatId)![0]!;
      const recovered = (trace: Record<string, unknown>[], seq: number, active = true) => ({
        type: 'conversation_snapshot', conversation_id: savedChatId, seq,
        content: {
          conversation: { ...wire.conversations.get(savedChatId), has_active_generation: active },
          messages: [...wire.messages.get(savedChatId)!, {
            id: 'answer-' + run.message_id, role: 'assistant', content: active ? delegation : delegation + after,
            request_user_part_id: run.message_id, metadata: { root_call_id: root.call_id }, unifiedEvents: trace,
          }],
          runs: [{ ...run, root_call_id: root.call_id, status: active ? 'running' : 'completed', done: !active }],
          parts: [], markers: [], is_active: active, active_run_ids: active ? [run.id] : [],
          cursor: { max_seq: seq, conversation_replay_version: 1 },
        },
      });
      wire.recovery([
        recovered(preceding, 8),
        recovered([...preceding, start, progress('Preparing', 6)], 9),
        recovered([...preceding, start, progress('Summarizing the notes', 10)], 10),
        recovered(settled, 14, false),
      ], true);
      wire.advance();
      await expect.poll(() => wire.calls.filter(call => call.path.endsWith('/stream')).length).toBe(1);
      await state('Reading the task');
      wire.advanceRecovery();
      await expect(row.locator('[data-acorn-agent-input-text]')).toHaveText('Recovered rehearsal notes');
      await state('Reading the task');
      wire.advanceRecovery();
      await state('Summarizing the notes');
      wire.finishRecovery();
      await expect(title).toHaveText('Default Sub-Agent');
      await expect(title).toHaveAttribute('aria-live', 'off');
      await expect(turn.getByText(after, { exact: true })).toBeVisible();
      await expect(summary).toBeFocused();
      if (expanded) await expect(details).toHaveAttribute('open', '');
      else await expect(details).not.toHaveAttribute('open', '');
      expect(wire.calls.filter(call => call.method === 'POST' && call.path.endsWith('/chat'))).toHaveLength(1);
    } finally {
      await close();
    }
  });
}

for (const reconnect of [false, true]) {
  test(`interleaved prose and independently expandable work survive ${reconnect ? 'reconnect and reload' : 'live completion and reload'}`, async ({ page, context }) => {
    const wire = sdkChatApi();
    const report = '<artifact-marker type="report" id="art_launch_confirmation" title="Launch confirmation" stream_status="complete" />';
    const savedReply = before + between + after + (reconnect ? report : '');
    const persistedEvents = reconnect ? savedEvents.map(event => event.content === after ? { ...event, content: after + report } : event) : savedEvents;
    wire.answer(savedReply);
    wire.saveTimeline(persistedEvents);
    const streamed = reconnect ? [...events.slice(0, 6), {
      type: 'stream_detached', seq: 7, content: { conversation_id: savedChatId },
    }] : events;
    wire.events(streamed);
    wire.hold(true);
    const { close } = await connectLiveChat(context, page, wire);
    try {
      await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
      await page.clock.install();
      const editor = page.getByRole('textbox', { name: 'Message', exact: true });
      await editor.fill('When is the launch? Please check the notes and calendar.');
      await editor.press('Enter');
      await wire.streamStarted;
      const liveStatus = page.locator('[data-acorn-agent-status-header] [aria-live="polite"]');
      await expect(liveStatus).toHaveAttribute('data-phase', 'starting');
      const emptyCaption = page.getByText('No response content.', { exact: true }).filter({ visible: true });
      await expect(emptyCaption).toHaveCount(0);
      const startingCopy = await liveStatus.innerText();
      await page.clock.fastForward(5_000);
      await expect(liveStatus).toHaveAttribute('data-phase', 'thinking');
      await expect(liveStatus).not.toHaveText(startingCopy);
      let directCopy = await liveStatus.innerText();
      if (!reconnect) {
        await page.clock.fastForward(10_000);
        await expect(liveStatus).not.toHaveText(directCopy);
        directCopy = await liveStatus.innerText();
        await page.clock.fastForward(15_000);
        await expect(liveStatus).not.toHaveText(directCopy);
        directCopy = await liveStatus.innerText();
      }
      wire.releaseFirstFrame();
      const transcript = page.locator('[data-acorn-workspace-turn-body]').filter({ hasText: before });
      const rows = transcript.locator(':scope > *');
      const group = (index: number) => transcript.locator('acorn-activity-group').nth(index).locator('[data-acorn-timeline-region="group"]');
      const summary = (index: number) => group(index).locator('summary').first();
      const open = (index: number) => group(index).locator('details').first();

      wire.advance();
      await expect(rows).toHaveCount(1);
      await expect(rows.first().getByText(before, { exact: true })).toBeVisible();
      await expect(rows.first().locator('[aria-busy="true"]')).toBeVisible();
      await expect(transcript.getByText('Response in progress…', { exact: true })).toHaveCount(0);
      await expect(emptyCaption).toHaveCount(0);
      await expect(liveStatus).toHaveText(directCopy);
      wire.advance();
      await expect(summary(0)).toContainText('Running 1 step');
      await expect(liveStatus).toHaveText('Running 1 tool');
      await expect(open(0)).toHaveAttribute('open', '');
      await summary(0).press('Space');
      await expect(open(0)).not.toHaveAttribute('open', '');
      wire.advance();
      await expect(summary(0)).toContainText('Ran 1 step');
      await expect(liveStatus).toHaveAttribute('data-phase', 'writing');
      const firstReview = await liveStatus.innerText();
      wire.advance();
      await expect(rows.nth(2).getByText(between, { exact: true })).toBeVisible();
      await expect(liveStatus).toHaveText(firstReview);
      wire.advance();
      await expect(summary(1)).toContainText('Running 1 step');
      await expect(liveStatus).toHaveText('Running 1 tool');
      await expect(open(1)).toHaveAttribute('open', '');
      await expect(open(0)).not.toHaveAttribute('open', '');
      await summary(0).click();
      await expect(open(0)).toHaveAttribute('open', '');
      await summary(0).focus();

      if (reconnect) {
        const run = wire.runs.get(savedChatId)![0]!;
        const recovered = (active: boolean, seq: number) => ({
          type: 'conversation_snapshot', conversation_id: savedChatId, seq,
          content: {
            conversation: { ...wire.conversations.get(savedChatId), has_active_generation: active },
            messages: [...wire.messages.get(savedChatId)!, {
              id: 'answer-' + run.message_id, role: 'assistant', content: savedReply,
              request_user_part_id: run.message_id, metadata: { root_call_id: root.call_id },
              unifiedEvents: active ? persistedEvents.slice(0, -1) : persistedEvents,
            }],
            runs: [{ ...run, root_call_id: root.call_id, status: active ? 'running' : 'completed', done: !active }],
            parts: [], markers: [], is_active: active, active_run_ids: active ? [run.id] : [],
            cursor: { max_seq: seq, conversation_replay_version: 1 },
          },
        });
        wire.recovery([recovered(true, events.length - 1), recovered(false, events.length)], true);
        wire.advance();
        await expect.poll(() => wire.calls.filter(call => call.path.endsWith('/stream')).length).toBe(1);
        await expect(rows.nth(4).getByText(after, { exact: true })).toBeVisible();
        await expect(rows.nth(5).getByRole('button', { name: 'Open Launch confirmation', exact: true })).toBeVisible();
        await expect(liveStatus).toHaveAttribute('data-phase', 'writing');
        await expect(page.getByRole('button', { name: 'Stop response', exact: true })).toBeVisible();
        await expect(open(0)).toHaveAttribute('open', '');
        await expect(summary(0)).toBeFocused();
        wire.finishRecovery();
      } else {
        wire.advance();
        await expect(summary(1)).toContainText('Ran 1 step');
        await expect(liveStatus).toHaveAttribute('data-phase', 'writing');
        await expect(liveStatus).not.toHaveText(firstReview);
        wire.advance();
        await expect(liveStatus).toHaveAttribute('data-phase', 'working');
        wire.advance();
        await expect(rows.nth(4).getByText(after, { exact: true })).toBeVisible();
        await expect(rows.nth(4).locator('[aria-busy="true"]')).toBeVisible();
        await expect(transcript.getByText('Response in progress…', { exact: true })).toHaveCount(0);
        await expect(liveStatus).toHaveAttribute('data-phase', 'writing');
        wire.advance();
      }

      const assertOrder = async () => {
        await expect(rows).toHaveCount(reconnect ? 6 : 5);
        await expect(rows.nth(0).getByText(before, { exact: true })).toBeVisible();
        await expect(rows.nth(1)).toContainText(notes.call_name);
        await expect(rows.nth(2).getByText(between, { exact: true })).toBeVisible();
        await expect(rows.nth(3)).toContainText(calendar.call_name);
        await expect(rows.nth(4).getByText(after, { exact: true })).toBeVisible();
        await expect(page.getByText(after, { exact: true })).toHaveCount(1);
        if (reconnect) await expect(rows.nth(5).getByRole('button', { name: 'Open Launch confirmation', exact: true })).toBeVisible();
        await expect(summary(0)).toContainText('Ran 1 step');
        await expect(summary(1)).toContainText('Ran 1 step');
        await expect(open(1)).not.toHaveAttribute('open', '');
      };
      await expect(page.getByRole('button', { name: 'Stop response', exact: true })).toBeHidden();
      await expect(liveStatus).toHaveCount(0);
      await assertOrder();
      await expect(open(0)).toHaveAttribute('open', '');
      await expect(summary(0)).toBeFocused();
      expect(wire.calls.filter(call => call.method === 'POST' && call.path.endsWith('/chat'))).toHaveLength(1);
      const reads = wire.calls.filter(call => call.path.endsWith('/timeline')).length;
      await page.reload();
      await assertOrder();
      await expect(liveStatus).toHaveCount(0);
      await expect(open(0)).not.toHaveAttribute('open', '');
      expect(wire.calls.filter(call => call.path.endsWith('/timeline')).length).toBeGreaterThan(reads);
      await page.setViewportSize({ width: 390, height: 844 });
      await assertOrder();
      await expect.poll(() => transcript.evaluate(element => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
    } finally {
      await close();
    }
  });
}
