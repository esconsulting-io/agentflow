import { expect, test } from '@playwright/test';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat, waitForChatComposer } from './chat-live-fixture';

test('summarizes same-name subagent runs without hiding later outcomes', async ({ page, context }) => {
  const wire = sdkChatApi();
  const reply = (call_id: string, content: string, outcomes: ('end' | 'error')[]) => {
    const root = { call_id, root_call_id: call_id, call_type: 'agent' };
    const runs = outcomes.flatMap((type, index) => {
      const run = { ...root, call_id: `${call_id}-run-${index}`, parent_call_id: call_id, call_type: 'sub_agent', call_name: 'Default Sub-Agent' };
      const metadata = { non_blocking: true, display_name: run.call_name };
      return [
        { ...run, type: 'start', content: { input: { blocking: false } }, metadata },
        { ...run, type, content: type === 'end' ? { result: 'Draft ready' } : 'Draft failed', metadata },
      ];
    });
    return {
      id: call_id, call_id, role: 'assistant', status: 'completed', content,
      unifiedEvents: [
        { ...root, type: 'start' }, ...runs,
        { ...root, type: 'delta', content },
        { ...root, type: 'end', content: { result: content } },
      ].map((event, index) => ({ ...event, seq: index + 1 })),
    };
  };
  wire.messages.set(savedChatId, [
    { id: 'draft-request', role: 'user', content: 'Prepare the ferry drafts.' },
    reply('finished-drafts', 'The first drafts are ready.', ['end', 'end']),
    { id: 'review-request', role: 'user', content: 'Ask for a second pass on the drafts.' },
    reply('reviewed-drafts', 'The second pass is complete.', ['end', 'end', 'error']),
  ]);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const groupFor = (content: string) => page.locator('[data-acorn-workspace-turn-body]').filter({ hasText: content }).locator('acorn-activity-group');
    const finished = groupFor('The first drafts are ready.');
    await expect(finished.getByText('2 sub-agent runs finished', { exact: true }).filter({ visible: true })).toBeVisible();
    const mixed = groupFor('The second pass is complete.');
    await expect(mixed.getByText('2 sub-agent runs finished, 1 failed', { exact: true }).filter({ visible: true })).toBeVisible();
    await mixed.locator('summary').first().press('Enter');
    const rows = mixed.locator('acorn-agent-call');
    await expect(rows).toHaveCount(3);
    for (const row of await rows.all()) {
      await expect(row.getByText('Default Sub-Agent', { exact: true }).filter({ visible: true })).toBeVisible();
    }
    await expect(rows.last().getByText('Failed', { exact: true }).filter({ visible: true })).toBeVisible();
  } finally {
    await close();
  }
});

test('async subagent activity stays live after the reply and stops one child after reload', async ({ page, context }) => {
  const wire = sdkChatApi();
  const updates = wire.watchBackground(savedChatId);
  const root = { call_id: 'root-call', root_call_id: 'root-call', call_type: 'agent' };
  const child = (call_id: string, call_name: string) => ({ ...root, call_id, call_name, parent_call_id: root.call_id, call_type: 'sub_agent' });
  const opening = child('opening-call', 'Opening');
  const closing = child('closing-call', 'Closing');
  const inner = { ...opening, call_id: 'opening-inner', parent_call_id: opening.call_id };
  const start = (call: typeof opening, status: string) => ({
    ...call, type: 'start', content: { input: { message: 'Draft part of the ferry poem', blocking: false } },
    metadata: { non_blocking: true, execution_status: status, display_name: call.call_name },
  });
  const task = (call: typeof opening, task_id: string, raw_status: string, blocked_on: object | null = null) => ({
    task_id, raw_status, kind: 'background_sub_agent', conversation_id: savedChatId, status: raw_status,
    tool_call_id: call.call_id, root_call_id: root.call_id, parent_call_id: root.call_id, stale: false, blocked_on,
  });
  const openingTask = 'job:ferry:opening';
  const closingTask = 'job:ferry:closing';
  wire.backgroundTasks.set(openingTask, task(opening, openingTask, 'processing', { kind: 'parent_reply', marker_id: 'opening-reply' }));
  wire.backgroundTasks.set(closingTask, task(closing, closingTask, 'queued'));
  const response = 'I’ve asked two agents to draft the ferry poem.';
  const question = 'Should the opening describe the shore or the deck?';
  const instruction = 'Start on the deck, at the ramp.';
  const draft = 'The ramp lifts before the gulls settle.';
  const numbered = (events: Record<string, unknown>[]) => events.map((event, index) => ({ ...event, seq: index + 1 }));
  const initial = numbered([
    { ...root, type: 'start', content: { role: 'agent' } },
    start(opening, 'running'), start(closing, 'queued'),
    { ...start(inner, 'running'), metadata: { show_in_timeline: false, display_name: 'Opening' } },
    { ...inner, type: 'delta', content: question, metadata: { message_kind: 'child_agent_message', sub_agent_name: 'Opening', message_mode: 'send_and_wait' } },
    { ...root, type: 'delta', content: response },
    { ...root, type: 'end', content: { role: 'agent', result: response } },
  ]);
  wire.answer(response);
  wire.events(initial);
  wire.saveTimeline(initial);
  const saveActivity = (events: Record<string, unknown>[]) => {
    const messages = wire.messages.get(savedChatId)!;
    wire.messages.set(savedChatId, messages.map(message => message.content === response ? { ...message, unifiedEvents: events } : message));
    updates.publish();
  };

  const { close } = await connectLiveChat(context, page, wire);
  try {
    const composer = await waitForChatComposer(page);
    await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
    await composer.fill('Ask one agent to draft the ferry poem opening and another to write the ending.');
    await composer.press('Enter');
    await expect(page.getByText(response, { exact: true })).toBeVisible();
    await expect.poll(updates.connected).toBe(1);

    const turn = page.locator('[data-acorn-workspace-turn-body]').filter({ hasText: response });
    const group = turn.locator('acorn-activity-group');
    const groupSummary = group.locator('[data-acorn-timeline-region="label"]').first();
    await expect(groupSummary).toHaveText('1 sub-agent run waiting for parent, 1 queued');
    const openingCard = group.locator('acorn-agent-call').first();
    await openingCard.locator('summary').first().press('Space');
    await openingCard.locator('summary').filter({ hasText: 'From Opening' }).press('Space');
    await expect(openingCard.getByText(question, { exact: true })).toBeVisible();
    await expect(openingCard.getByText('Waiting for reply', { exact: true })).toBeVisible();

    wire.backgroundTasks.set(openingTask, task(opening, openingTask, 'processing'));
    updates.publish();
    await expect(groupSummary).toHaveText('1 sub-agent run running, 1 queued');
    await expect(openingCard.getByText(question, { exact: true })).toBeVisible();
    await expect(openingCard.getByText('Waiting for reply', { exact: true })).toHaveCount(0);

    wire.backgroundTasks.set(openingTask, task(opening, openingTask, 'completed'));
    wire.backgroundTasks.set(closingTask, task(closing, closingTask, 'processing'));
    const completedOpening = [...initial,
      { ...opening, type: 'message', role: 'injected_user', content: instruction, seq: 8, metadata: { message_kind: 'parent_agent_message', source_agent_name: 'MainAgent' } },
      { ...opening, type: 'end', content: { result: draft }, seq: 9 },
    ];
    saveActivity(completedOpening);
    await expect(groupSummary).toHaveText('1 sub-agent run finished, 1 running');
    const exchange = openingCard.getByRole('list', { name: 'Agent messages', exact: true });
    await expect(exchange).toHaveCount(1);
    const messages = exchange.getByRole('listitem');
    await expect(messages).toHaveCount(2);
    await openingCard.locator('summary').filter({ hasText: 'From MainAgent' }).press('Space');
    await expect(messages.first().getByText(question, { exact: true })).toBeVisible();
    await expect(messages.last().getByText(instruction, { exact: true })).toBeVisible();
    const [previousBody, label, body] = await Promise.all([
      messages.first().locator('[data-acorn-exchange-body]').boundingBox(),
      messages.last().locator('summary').boundingBox(),
      messages.last().locator('[data-acorn-exchange-body]').boundingBox(),
    ]);
    expect(previousBody).not.toBeNull();
    expect(label).not.toBeNull();
    expect(body).not.toBeNull();
    const spacing = { within: body!.y - (label!.y + label!.height), between: label!.y - (previousBody!.y + previousBody!.height) };
    expect(spacing.within).toBeGreaterThanOrEqual(0);
    expect(spacing.within).toBeLessThanOrEqual(spacing.between);
    await expect(openingCard.getByText(draft, { exact: true })).toBeVisible();
    await expect(openingCard.getByText('Waiting for reply', { exact: true })).toHaveCount(0);

    await page.reload();
    await expect(page.getByRole('textbox', { name: 'Message', exact: true })).toBeVisible({ timeout: 45_000 });
    await expect(groupSummary).toHaveText('1 sub-agent run finished, 1 running');
    await expect.poll(updates.connected).toBe(1);
    const closingCard = group.locator('acorn-agent-call').last();
    await closingCard.locator('summary').first().click();
    const stopClosing = closingCard.getByRole('button', { name: 'Stop Closing', exact: true });
    const updateFailure = 'GET /api/v1/conversations/' + savedChatId + '/changes/stream';
    const refreshActivity = page.getByRole('button', { name: 'Refresh subagent activity', exact: true });
    await expect(stopClosing).toBeEnabled();
    wire.failures.set(updateFailure, 403);
    updates.disconnect();
    await expect(refreshActivity).toBeVisible({ timeout: 5000 });
    await expect(stopClosing).toHaveCount(0);
    wire.failures.delete(updateFailure);
    await refreshActivity.click();
    await expect(refreshActivity).toBeHidden();
    await expect.poll(updates.connected).toBe(1);

    const failureKey = 'POST /api/v1/cancel/background-task/' + encodeURIComponent(closingTask);
    wire.failures.set(failureKey, 503);
    await stopClosing.press('Enter');
    await expect(closingCard.getByRole('button', { name: 'Retry stopping Closing', exact: true })).toBeVisible();
    await expect(closingCard.locator('summary').first()).toBeFocused();
    wire.failures.delete(failureKey);
    await closingCard.getByRole('button', { name: 'Retry stopping Closing', exact: true }).click();
    await expect(groupSummary).toHaveText('1 sub-agent run finished, 1 stopping');

    wire.backgroundTasks.set(closingTask, task(closing, closingTask, 'cancelled'));
    saveActivity([...completedOpening, { ...closing, type: 'end', content: { cancelled: true }, seq: 10 }]);
    await expect(groupSummary).toHaveText('1 sub-agent run finished, 1 stopped');
    await expect(page.getByText(response, { exact: true })).toBeVisible();
    wire.messages.get(savedChatId)!.push({
      id: 'late-ferry-follow-up', role: 'assistant', status: 'completed', content: 'The opening draft is ready to read.',
    });
    updates.publish();
    await expect(page.getByText('The opening draft is ready to read.', { exact: true })).toBeVisible();
    wire.failures.set(updateFailure, 503);
    updates.disconnect();
    await expect(refreshActivity).toBeVisible({ timeout: 10_000 });
    await expect(groupSummary).toHaveText('1 sub-agent run finished, 1 stopped');
    wire.failures.delete(updateFailure);
    await refreshActivity.click();
    await expect.poll(updates.connected).toBe(1);
    await expect(refreshActivity).toBeHidden();
    expect(wire.calls.filter(request => request.method === 'POST' && request.path.includes('/cancel/')).map(request => request.path)).toEqual([
      '/api/v1/cancel/background-task/' + encodeURIComponent(closingTask),
      '/api/v1/cancel/background-task/' + encodeURIComponent(closingTask),
    ]);
  } finally {
    await close();
  }
});
