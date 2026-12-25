import { expect, test as base, type Page } from '@playwright/test';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { modelInfo, setCreationModels } from '../fixtures/sdk/create';
import { connectLiveChat, waitForChatComposer } from './chat-live-fixture';

const test = base.extend<{ wire: ReturnType<typeof sdkChatApi>; open: () => Promise<void> }>({
  wire: async ({}, use) => { await use(sdkChatApi()); },
  open: async ({ context, page, wire }, use) => {
    let close: (() => Promise<void>) | undefined;
    try {
      await use(async () => {
        ({ close } = await connectLiveChat(context, page, wire));
        await expect(page.getByText('My saved answer', { exact: true })).toBeVisible({ timeout: 45_000 });
      });
    } finally {
      await close?.();
    }
  },
});

test.describe.configure({ mode: 'parallel' });

const transcript = (page: Page) => page.getByRole('list', { name: 'Conversation messages', exact: true });
const eventRow = (page: Page, label: string) => transcript(page)
  .getByRole('group', { name: 'Conversation event', exact: true })
  .filter({ hasText: label });
const input = (page: Page) => page.getByRole('textbox', { name: 'Message', exact: true });
const now = Date.parse('2026-11-24T17:35:00Z');

function event(id: string, trigger: string, content: string, details: Record<string, unknown> = {}) {
  return { id, role: 'event', type: 'event', content, timestamp: now, metadata: { trigger_type: trigger, ...details } };
}

const persisted = [
  ['run stop', 'user_cancellation', 'User cancelled conversation run', 'Response stopped.'],
  ['call stop', 'user_cancellation', 'User cancelled execution', 'Execution stopped.'],
  ['conversation-wide stop', 'user_cancellation', 'User cancelled executions for this conversation', 'All executions for this conversation stopped.'],
  ['goal started', 'goal_started', 'Goal started', 'Goal started.'],
  ['goal continued', 'goal_progress', 'Continuing goal', 'Continuing goal.'],
  ['goal completed', 'goal_completed', 'Goal completed in 4 minutes', 'Goal completed in 4 minutes.'],
  ['goal woke', 'goal_wake', 'Vendor agreement approved', 'Vendor agreement approved'],
  ['artifact sent', 'artifact_action', 'Draft email sent', 'Draft email sent'],
  ['artifact follow-up', 'artifact_action_follow_up', 'Draft email: sent', 'Draft email: sent'],
  ['Wiki created', 'wiki_update', 'Created Wiki page projects/kickoff.md', 'Created Wiki page projects/kickoff.md'],
  ['Wiki updated', 'wiki_update', 'Updated Wiki page onboarding/handoff.md', 'Updated Wiki page onboarding/handoff.md'],
  ['scheduled sleep', 'scheduled_sleep', '', 'Scheduled sleep'],
  ['historical answer', 'question_answered', '', 'Question answered.'],
  ['unknown event', 'report_published', 'Release notes are ready', 'Release notes are ready'],
  ['missing public label', 'future_event', '', 'System event'],
] as const;

for (const [name, kind, content, label] of persisted) {
  test(`saved checkpoint shows ${name} with its own timestamp`, async ({ page, wire, open }) => {
    await page.clock.setFixedTime(now + 15_000);
    wire.messages.get(savedChatId)!.push(event('evt-' + name, kind, content));
    await open();
    const row = eventRow(page, label);
    await expect(row).toHaveCount(1);
    await expect(row.getByText(label, { exact: true })).toBeVisible();
    await expect(row.locator('time')).toHaveText('Just now');
    await expect(row.locator('time')).toHaveAttribute('datetime', '2026-11-24T17:35:00.000Z');
    await expect(row.getByRole('button')).toHaveCount(0);
  });
}

test('legacy cancellation renders a checkpoint and hidden context stays out of the transcript', async ({ page, wire, open }) => {
  wire.messages.get(savedChatId)!.push(
    { id: 'legacy-stop', type: 'event', role: 'event', content: '<audit>Internal cancellation log</audit>', metadata: { kind: 'user_cancellation' } },
    event('hidden-summary', 'artifact_summary', 'Internal artifact prompt', { show_in_timeline: false }),
    event('hidden-goal', 'goal_transition', 'Internal goal journal', { show_in_timeline: false }),
    event('hidden-seed', 'background_follow_up', 'Internal wake instructions', { fully_hidden: true }),
  );
  await open();
  await expect(eventRow(page, 'Stopped by user.')).toBeVisible();
  await expect(transcript(page)).not.toContainText(/Internal cancellation log|Internal artifact prompt|Internal goal journal|Internal wake instructions/);
  await expect(eventRow(page, 'Stopped by user.').locator('time')).toHaveCount(0);
});

test('compaction keeps both summaries independent and earlier messages readable after reload', async ({ page, wire, open }) => {
  const rows = wire.messages.get(savedChatId)!;
  rows.splice(1, 0, event('history-one', 'history_compaction', 'Compacted earlier history', {
    compacted_count: 1, covered_until_seq: 3, summary_text: 'The handoff date is Friday.',
  }));
  rows.push(event('history-two', 'history_compaction', 'Compacted earlier history', {
    compacted_count: 12, covered_until_seq: 20, summary_text: 'Operations owns the handoff checklist.',
  }), event('history-three', 'history_compaction', 'History summarized'));
  await open();
  const first = transcript(page).getByRole('listitem').filter({ hasText: 'History summarized · 1 earlier message' });
  const second = transcript(page).getByRole('listitem').filter({ hasText: 'History summarized · 12 earlier messages' });
  const firstToggle = first.getByRole('button', { name: 'Show summary', exact: true });
  const secondToggle = second.getByRole('button', { name: 'Show summary', exact: true });
  await firstToggle.press('Enter');
  await expect(first.getByText('The handoff date is Friday.', { exact: true })).toBeVisible();
  await expect(secondToggle).toHaveAttribute('aria-expanded', 'false');
  await secondToggle.press('Space');
  await expect(second.getByText('Operations owns the handoff checklist.', { exact: true })).toBeVisible();
  const hide = first.getByRole('button', { name: 'Hide summary', exact: true });
  await hide.click();
  await expect(firstToggle).toBeFocused();
  await expect(first.getByText('The handoff date is Friday.', { exact: true })).toBeHidden();
  await expect(transcript(page).getByRole('button', { name: /^Restore/ })).toHaveCount(0);
  await page.reload();
  await expect(firstToggle).toBeVisible();
  await expect(secondToggle).toBeVisible();
  await expect(page.getByText('My saved question', { exact: true })).toBeVisible();
  await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
});

test('a read-only checkpoint opens a safe source and leaves an invalid source passive', async ({ page, wire, open }) => {
  Object.assign(wire.conversations.get(savedChatId)!, { access_level: 'viewer' });
  wire.messages.get(savedChatId)!.push(
    event('source-safe', 'goal_wake', 'Vendor agreement approved', { trigger_link: { url: 'https://example.com/agreement' } }),
    event('source-invalid', 'future_event', 'Other update', { trigger_link: { url: 'data:text/plain,untrusted', label: 'Open source' } }),
  );
  await open();
  const source = eventRow(page, 'Vendor agreement approved').getByRole('link', { name: 'Vendor agreement approved - Open source', exact: true });
  await expect(source).toHaveAttribute('href', 'https://example.com/agreement');
  await expect(source).toHaveAttribute('target', '_blank');
  await expect(source).toHaveAttribute('rel', 'noopener noreferrer');
  await expect(eventRow(page, 'Other update').getByRole('link')).toHaveCount(0);
  await expect(eventRow(page, 'Other update')).toBeVisible();
});

for (const [status, label] of [
  ['waiting', 'Goal is waiting.'],
  ['blocked', 'Goal is blocked.'],
  ['paused', 'Goal is paused.'],
] as const) {
  test(`the live goal checkpoint reflects ${status} and disappears when work resumes`, async ({ page, wire, open }) => {
    const saved = wire.conversations.get(savedChatId)!;
    Object.assign(saved, { has_active_goal: true, active_goal_id: 'delivery-goal', active_goal_status: status });
    await open();
    await expect(eventRow(page, label)).toBeVisible();
    await expect(transcript(page).getByRole('listitem').last()).toContainText(label);
    saved.active_goal_status = 'in_progress';
    await page.reload();
    await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
    await expect(eventRow(page, label)).toHaveCount(0);
  });
}

test('one submitted model checkpoint stays attached to the affected turn', async ({ page, wire, open }) => {
  const standard = modelInfo('standard-model', { name: 'Standard model' });
  const fast = modelInfo('fast-model', { name: 'Fast model' });
  Object.assign(standard, { supported_reasoning_efforts: ['low', 'high'] });
  Object.assign(fast, { supported_reasoning_efforts: ['low', 'high'] });
  setCreationModels(wire.base.core.state, [standard, fast]);
  Object.assign(wire.base.core.roots[0]!, { llm_config: { model: 'standard-model' } });
  await open();
  await page.getByRole('button', { name: /^Model:/ }).click();
  await page.getByRole('menuitem', { name: /^Model:/ }).click();
  await page.getByRole('menuitemradio', { name: 'Fast model', exact: true }).click();
  await expect(eventRow(page, 'Next message will use Fast model.')).toBeVisible();
  await input(page).fill('Summarize the release decision');
  await input(page).press('Enter');
  await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
  const committed = eventRow(page, 'Model changed from Standard model to Fast model.');
  await expect(committed).toHaveCount(1);
  await expect(eventRow(page, 'Next message will use Fast model.')).toHaveCount(0);
  await page.reload();
  await expect(committed).toHaveCount(1);
  const rows = await transcript(page).getByRole('listitem').allTextContents();
  expect(rows.findIndex(text => text.includes('Model changed from Standard model')) + 1)
    .toBe(rows.findIndex(text => text.includes('Summarize the release decision')));
});

async function chooseModel(page: Page, name: string) {
  await page.getByRole('button', { name: /^Model:/ }).click();
  await page.getByRole('menuitem', { name: /^Model:/ }).click();
  await page.getByRole('menuitemradio', { name, exact: true }).click();
}

async function chooseReasoning(page: Page, name: string) {
  await page.getByRole('button', { name: /^Model:/ }).click();
  await page.getByRole('menuitem', { name: /^Effort:/ }).click();
  await page.getByRole('menuitemradio', { name, exact: true }).click();
}

const agentCheckpoint = 'Agent changed from SDK Coordinator to Release reviewer.';
const modelCheckpoint = 'Model changed from Standard model to Fast model.';
const reasoningCheckpoint = 'Reasoning changed from Low to High.';
const configurationCases = [
  { name: 'agent', agent: true, labels: [agentCheckpoint] },
  { name: 'model', model: true, labels: [modelCheckpoint] },
  { name: 'reasoning', reasoning: true, labels: [reasoningCheckpoint] },
  { name: 'model and reasoning', model: true, reasoning: true, labels: [`${modelCheckpoint} ${reasoningCheckpoint}`] },
  { name: 'agent, model and reasoning', agent: true, model: true, reasoning: true,
    labels: [agentCheckpoint, `${modelCheckpoint} ${reasoningCheckpoint}`] },
] satisfies { name: string; agent?: boolean; model?: boolean; reasoning?: boolean; labels: string[] }[];

for (const scenario of configurationCases) {
  test(`the ${scenario.name} checkpoint is in view with the prompt before the reply`, async ({ page, wire, open }, info) => {
    wire.hold(true);
    await page.setViewportSize({ width: 1440, height: 900 });
    const root = wire.base.core.roots[0]!;
    Object.assign(root, { llm_config: { model: 'standard-model' } });
    wire.base.core.roots.push({
      ...root, id: '90000000-0000-4000-8000-000000000009', name: 'ReleaseReviewer',
      display_name: 'Release reviewer', can_be_chat_root: true,
    } as typeof root);
    setCreationModels(wire.base.core.state, ['standard-model', 'fast-model'].map((id, index) =>
      Object.assign(modelInfo(id, { name: index ? 'Fast model' : 'Standard model' }), {
        supported_reasoning_efforts: ['low', 'high'],
      })));
    const saved = wire.messages.get(savedChatId)!;
    Object.assign(saved.at(-1)!, {
      metadata: { model: 'standard-model', ...(scenario.reasoning && { reasoning: {mode:"effort",effort:"low"} }) },
    });
    saved.unshift(
      { id: 'review-prompt', role: 'user', content: 'What did we cover at the earlier review?' },
      {
        id: 'review-answer', role: 'assistant',
        content: Array.from({ length: 28 }, (_, index) => `We reviewed milestone ${index + 1} with the delivery team.`).join('\n\n'),
      },
    );
    await open();
    if (scenario.agent) {
      await page.getByRole('button', { name: /^Agent:/ }).click();
      await page.getByRole('option', { name: 'Release reviewer', exact: true }).click();
    }
    if (scenario.model) await chooseModel(page, 'Fast model');
    if (scenario.reasoning) await chooseReasoning(page, 'High');
    const prompt = 'Which release decisions still need approval?';
    await input(page).fill(prompt);
    await input(page).press('Enter');
    await wire.streamStarted;
    await expect(transcript(page).getByText(prompt, { exact: true })).toBeInViewport();
    await page.screenshot({ path: info.outputPath('checkpoints-before-reply.png') });
    for (const label of scenario.labels) await expect(eventRow(page, label)).toBeInViewport({ ratio: 0.95 });
  });
}

for (const changedModel of [false, true]) {
  test(`setting reasoning ${changedModel ? 'with a model change' : 'on the same model'} persists one checkpoint`, async ({ page, wire, open }) => {
    Object.assign(wire.base.core.roots[0]!, { llm_config: { model: 'standard-model' } });
    setCreationModels(wire.base.core.state, ['standard-model', 'fast-model'].map((id, i) =>
      Object.assign(modelInfo(id, { name: i ? 'Fast model' : 'Standard model' }), { supported_reasoning_efforts: ['low', 'high'] })));
    Object.assign(wire.messages.get(savedChatId)!.at(-1)!, { metadata: { model: 'standard-model', reasoning: {mode:"effort",effort:"low"} } });
    await open();
    if (changedModel) await chooseModel(page, 'Fast model');
    await chooseReasoning(page, 'High');
    await expect(eventRow(page, 'Reasoning changed from Low to High.')).toHaveCount(0);
    await input(page).fill('Review the remaining checklist.');
    await input(page).press('Enter');
    await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
    const reasoning = 'Reasoning changed from Low to High.';
    const label = changedModel ? 'Model changed from Standard model to Fast model. ' + reasoning : reasoning;
    await expect(eventRow(page, label)).toHaveCount(1);
    const send = wire.calls.find(call => call.method === 'POST' && call.path.endsWith('/chat'));
    expect(send?.body).toMatchObject({ chat_configuration_changes: [{
      kind: 'model',
      from_id: 'standard-model',
      to_id: changedModel ? 'fast-model' : 'standard-model',
      from_reasoning: { mode: 'effort', effort: 'low' },
      to_reasoning: { mode: 'effort', effort: 'high' },
    }] });
    await page.reload();
    await expect(input(page)).toBeVisible({ timeout: 45_000 });
    await expect(eventRow(page, label)).toHaveCount(1);
  });
}

test('a retired reasoning effort in history cannot block the newly selected effort', async ({ page, wire, open }) => {
  Object.assign(wire.base.core.roots[0]!, { llm_config: { model: 'standard-model' } });
  setCreationModels(wire.base.core.state, [
    Object.assign(modelInfo('standard-model', { name: 'Standard model' }), { supported_reasoning_efforts: ['low', 'high'] }),
  ]);
  Object.assign(wire.messages.get(savedChatId)!.at(-1)!, {
    metadata: { model: 'standard-model', reasoning: {mode:"effort",effort:"max"} },
  });
  await open();
  await chooseReasoning(page, 'High');
  await input(page).fill('Confirm the release checklist.');
  await input(page).press('Enter');
  await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
  const send = wire.calls.find(call => call.method === 'POST' && call.path.endsWith('/chat'));
  expect(send?.body).toMatchObject({
    chat_configuration_changes: [{ from_reasoning: { mode: 'omitted' }, to_reasoning: { mode: 'effort', effort: 'high' } }],
  });
  await expect(eventRow(page, 'Reasoning changed from Default to High.')).toHaveCount(1);
});

test('saved agent switch uses the picker term and stays before the owning turn', async ({ page, wire, open }) => {
  const sent = wire.messages.get(savedChatId)!;
  sent.push(
    event('ctx_chat_configuration_follow-up_root_agent', 'chat_configuration_changed',
      'Switched from Support agent to Release reviewer', {
        chat_change_kind: 'root_agent', chat_change_from_id: 'support', chat_change_to_id: 'release',
        chat_change_from: 'Support agent', chat_change_to: 'Release reviewer',
      }),
    { id: 'follow-up', role: 'user', content: 'Review the release checklist.' },
    { id: 'follow-up-answer', role: 'assistant', content: 'The checklist is complete.' },
  );
  await open();
  const label = 'Agent changed from Support agent to Release reviewer.';
  await expect(eventRow(page, label)).toHaveCount(1);
  const rows = await transcript(page).getByRole('listitem').allTextContents();
  expect(rows.findIndex(text => text.includes(label)) + 1)
    .toBe(rows.findIndex(text => text.includes('Review the release checklist.')));
});

for (const nested of [false, true]) test(`an artifact checkpoint ${nested ? 'inside a reply' : 'between turns'} opens the conversation panel`, async ({ page, wire, open }) => {
  const id = 'artifact-checkpoint-notes';
  wire.artifacts.set(id, { id, conversation_id: savedChatId, artifact_type: 'timeline',
    content: { title: 'Delivery notes', items: [{ name: 'Friday handoff', status: 'current', date: '2026-11-27' }] }, state: {} });
  const checkpoint = event('evt-notes', 'artifact_action', 'Delivery notes saved', {
    internal_action: { type: 'open_artifact', label: 'Open artifact', artifact_id: id, artifact_type: 'timeline' },
  });
  const messages = wire.messages.get(savedChatId)!;
  if (nested) {
    const callId = 'delivery-notes-call';
    Object.assign(messages.at(-1)!, {
      call_id: callId, metadata: { root_call_id: callId },
      unifiedEvents: [{ ...checkpoint, call_id: callId }],
    });
  } else messages.push(checkpoint);
  await open();
  await eventRow(page, 'Delivery notes saved').getByRole('button', { name: 'Delivery notes saved - Open artifact', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Delivery notes', exact: true })).toBeVisible();
});

test('a Wiki checkpoint opens the encoded page through the existing route', async ({ page, wire, open }) => {
  const path = 'onboarding/handoff.md';
  wire.messages.get(savedChatId)!.push(event('evt-wiki', 'wiki_update', 'Updated Wiki page ' + path, {
    internal_action: { type: 'open_wiki_page', label: 'Open Wiki page', path },
  }));
  await open();
  await input(page).fill('Keep the next message ready.');
  const link = eventRow(page, 'Updated Wiki page ' + path).getByRole('link', { name: 'Updated Wiki page ' + path + ' - Open Wiki page', exact: true });
  const [wiki] = await Promise.all([page.waitForEvent('popup'), link.click()]);
  await expect(wiki).toHaveURL(url => url.pathname === '/context/wiki' && url.searchParams.get('wikiPage') === path);
  await expect(input(page)).toHaveText('Keep the next message ready.');
  await wiki.close();
});

test('a completed goal checkpoint recovers its authorized details after a read failure', async ({ page, wire, open }) => {
  wire.messages.get(savedChatId)!.push(event('evt-delivery-complete', 'goal_completed', 'Goal completed in 4 minutes', {
    internal_action: { type: 'open_conversation_goal', label: 'Open goal', conversation_id: savedChatId },
  }));
  const fetch = wire.fetcher;
  let goalReads = 0;
  let releaseFirstRead!: () => void;
  const firstRead = new Promise<void>(resolve => { releaseFirstRead = resolve; });
  wire.fetcher = async (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    if (url.pathname.endsWith('/conversations/' + savedChatId + '/goal')) {
      goalReads++;
      if (goalReads === 1) await firstRead;
      if (goalReads <= 2) return Response.json({ detail: 'Goal temporarily unavailable' }, { status: 503 });
      return Response.json({
        conversation_id: savedChatId,
        goal: { id: 'delivery-goal', conversation_id: savedChatId, objective: 'Prepare the delivery handoff',
          status: 'completed', autonomy: 'supervised', version: 4, created_at: '2026-11-24T17:31:00Z',
          updated_at: '2026-11-24T17:35:00Z', current_summary: 'The checklist was delivered.', elapsed_seconds: 240,
          is_overdue: false, is_active: false, is_paused: false, is_archived: false },
        timeline_total: 0, criteria: [], continuations: [], timeline: [],
      });
    }
    return fetch(input, init);
  };
  await open();
  const goal = eventRow(page, 'Goal completed in 4 minutes.').getByRole('button', { name: 'Goal completed in 4 minutes. - Open goal', exact: true });
  await goal.press('Enter');
  const dialog = page.getByRole('dialog', { name: 'Goal details', exact: true });
  try {
    const loading = dialog.getByRole('status').filter({ hasText: 'Loading goal details…' });
    await expect(loading.locator('acorn-loading-indicator')).toBeVisible();
  } finally {
    releaseFirstRead();
  }
  const alert = dialog.locator('acorn-inline-alert');
  await expect(alert.getByRole('alert')).toHaveText('Couldn’t load goal details.');
  expect(goalReads).toBe(2);
  await alert.getByRole('button', { name: 'Try again', exact: true }).press('Enter');
  await expect(page.getByRole('heading', { name: 'Prepare the delivery handoff', exact: true })).toBeVisible();
  await expect(page.getByText('The checklist was delivered.', { exact: true })).toBeVisible();
  await expect(alert).toHaveCount(0);
  expect(goalReads).toBe(3);
  await page.keyboard.press('Escape');
  await expect(goal).toBeFocused();
});

test('a confirmed Stop shows one checkpoint when the service has no saved marker', async ({ page, wire, open }) => {
  wire.hold(true);
  await open();
  await input(page).fill('Wait while I check the handoff');
  await input(page).press('Enter');
  await wire.streamStarted;
  await page.getByRole('button', { name: 'Stop response', exact: true }).click();
  await expect(eventRow(page, 'Response stopped.')).toHaveCount(1);
  await expect(transcript(page)).toContainText('Wait while I check the handoff');
});

test('a failed Stop does not announce a response stop', async ({ page, wire, open }) => {
  wire.hold(true);
  await open();
  await input(page).fill('Wait for the delivery checklist');
  await input(page).press('Enter');
  await wire.streamStarted;
  const fetch = wire.fetcher;
  wire.fetcher = (source, init) => new URL(source instanceof Request ? source.url : source).pathname.includes('/cancel')
    ? Promise.resolve(Response.json({ detail: 'Cannot stop this response' }, { status: 422 }))
    : fetch(source, init);
  await page.getByRole('button', { name: 'Stop response', exact: true }).click();
  await expect(page.getByText(/could not be confirmed/i)).toBeVisible();
  await expect(eventRow(page, 'Response stopped.')).toHaveCount(0);
});

for (const [kind, requirement] of [
  ['needs_review', 'review'], ['needs_reply', 'reply'], ['needs_approval', 'approval'],
] as const) {
  test(`a waiting goal tells the reader it needs their ${requirement}`, async ({ page, wire, open }) => {
    Object.assign(wire.conversations.get(savedChatId)!, {
      has_active_goal: true, active_goal_id: 'goal-procurement', active_goal_status: 'waiting',
    });
    wire.markers.set('goal-marker', {
      id: 'goal-marker', conversation_id: savedChatId, user_id: null, kind, state: 'active',
      source_type: 'goal', source_id: 'goal-procurement', value: {},
      created_at: new Date(now).toISOString(), updated_at: new Date(now).toISOString(), resolved_at: null,
    });
    const label = `Goal is waiting for your ${requirement}.`;
    await open();
    await expect(transcript(page).getByRole('listitem').last()).toContainText(label);
    wire.messages.get(savedChatId)!.push(event('goal-waiting', 'goal_waiting', label));
    await page.reload();
    await waitForChatComposer(page);
    await expect(eventRow(page, label)).toHaveCount(1);
  });
}

test('a background checkpoint stays unique across stream updates and reload', async ({ page, wire, open }) => {
  const saved = wire.conversations.get(savedChatId)!;
  saved.has_active_generation = true;
  const follower = wire.followSaved(savedChatId);
  await open();
  await expect.poll(follower.connected).toBe(1);
  const update = event('vendor-update', 'goal_wake', 'Vendor agreement approved');
  wire.messages.get(savedChatId)!.push(update);
  follower.publish();
  const row = eventRow(page, 'Vendor agreement approved');
  await expect(row).toHaveCount(1);
  follower.publish();
  saved.has_active_generation = false;
  follower.publish();
  await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeVisible();
  await expect(row).toHaveCount(1);
  await page.reload();
  await expect(row).toHaveCount(1);
});

test('an inaccessible goal checkpoint keeps its details out of the conversation', async ({ page, wire, open }) => {
  wire.messages.get(savedChatId)!.push(event('goal-unavailable', 'goal_completed', 'Goal completed', {
    internal_action: { type: 'open_conversation_goal', label: 'Open goal', conversation_id: savedChatId },
  }));
  wire.failures.set(`GET /api/v1/conversations/${savedChatId}/goal`, 404);
  await open();
  const trigger = eventRow(page, 'Goal completed.').getByRole('button', { name: 'Goal completed. - Open goal', exact: true });
  await trigger.press('Enter');
  const dialog = page.getByRole('dialog', { name: 'Goal details', exact: true });
  await expect(dialog.getByText('Goal details are unavailable.', { exact: true })).toBeVisible();
  await expect(dialog.getByRole('button', { name: 'Try again' })).toHaveCount(0);
  await dialog.getByRole('button', { name: 'Close goal details', exact: true }).click();
  await expect(trigger).toBeFocused();
  await expect(transcript(page)).toContainText('My saved answer');
});

test('a changed agent is marked before its first message while the response is streaming', async ({ page, wire, open }) => {
  const root = wire.base.core.roots[0]!;
  wire.base.core.roots.push({
    ...root, id: '90000000-0000-4000-8000-000000000009', name: 'DeliveryReviewer',
    display_name: 'Delivery reviewer', can_be_chat_root: true,
  } as typeof root);
  wire.hold(true);
  await open();
  await page.getByRole('button', { name: /^Agent:/ }).click();
  await page.getByRole('option', { name: 'Delivery reviewer', exact: true }).click();
  const row = eventRow(page, 'Agent changed from SDK Coordinator to Delivery reviewer.');
  await expect(row).toHaveCount(0);
  await input(page).fill('Review the handoff dates.');
  await input(page).press('Enter');
  await wire.streamStarted;
  await expect(row).toHaveCount(1);
  const texts = await transcript(page).getByRole('listitem').allTextContents();
  expect(texts.findIndex(text => text.includes('Agent changed from SDK Coordinator')) + 1)
    .toBe(texts.findIndex(text => text.includes('Review the handoff dates.')));
  for (let frame = 0; frame < 6; frame++) wire.advance();
  await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
  await expect(row).toHaveCount(1);
});

test('an automatic follow-up cannot move or repeat the reasoning change on the next send', async ({
  page,
  wire,
  open,
}) => {
  Object.assign(wire.base.core.roots[0]!, { llm_config: { model: 'standard-model' } });
  setCreationModels(wire.base.core.state, [
    Object.assign(modelInfo('standard-model', { name: 'Standard model' }), {
      supported_reasoning_efforts: ['low', 'high'],
    }),
  ]);
  const rows = wire.messages.get(savedChatId)!;
  Object.assign(rows.at(-1)!, { metadata: { model: 'standard-model', reasoning_effort: 'low' } });
  rows.push(
    event('change', 'chat_configuration_changed', reasoningCheckpoint, {
      chat_change_kind: 'model',
      chat_change_from_id: 'standard-model',
      chat_change_to_id: 'standard-model',
      chat_change_reasoning_effort_from: 'low',
      chat_change_reasoning_effort_to: 'high',
    }),
    { id: 'first', role: 'user', content: 'First high prompt' },
    {
      id: 'first-answer',
      role: 'assistant',
      content: 'Please clarify',
      metadata: { model: 'standard-model', reasoning_effort: 'high' },
    },
    event('answer', 'question_answered', 'Question answered.'),
    {
      id: 'follow',
      role: 'assistant',
      content: 'Got it',
      metadata: { trigger_seed_part_id: 'hidden-question', model: 'standard-model', reasoning_effort: 'low' },
    },
  );
  await open();
  await chooseReasoning(page, 'High');
  await input(page).fill('Next high prompt');
  await input(page).press('Enter');
  await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
  const send = wire.calls.find((call) => call.method === 'POST' && call.path.endsWith('/chat'));
  expect(send?.body.reasoning).toEqual({ mode: 'effort', effort: 'high' });
  expect(send?.body).not.toHaveProperty('chat_configuration_changes');
  for (const reload of [false, true]) {
    if (reload) await page.reload();
    await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
    await expect(eventRow(page, reasoningCheckpoint)).toHaveCount(1);
    await expect(eventRow(page, 'Question answered.')).toHaveCount(1);
    await expect(transcript(page)).toHaveText(
      /Reasoning changed.*First high prompt.*Question answered.*Got it.*Next high prompt/s,
    );
  }
});

test('all saved notice types retain their original order and timestamps across a send and reload', async ({
  page,
  wire,
  open,
}) => {
  const history = wire.messages.get(savedChatId)!;
  const labels = persisted.map(([, , , label]) => label);
  history.push(
    ...persisted.map(([name, kind, content], i) => ({
      ...event('ordered-' + i, kind, content),
      timestamp: now + i * 1000,
    })),
  );
  await open();
  const notices = transcript(page).getByRole('group', { name: 'Conversation event', exact: true });
  const read = () =>
    notices.evaluateAll((nodes) => nodes.map((node) => [node.textContent, node.querySelector('time')?.dateTime]));
  await expect(notices).toHaveCount(labels.length);
  const baseline = await read();
  for (const [i, label] of labels.entries()) {
    expect(baseline[i]?.[0]).toContain(label);
    expect(baseline[i]?.[1]).toEqual(new Date(now + i * 1000).toISOString());
  }
  await input(page).fill('Another independent turn');
  await input(page).press('Enter');
  for (const reload of [false, true]) {
    if (reload) await page.reload();
    await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
    expect(await read()).toEqual(baseline);
    await expect(transcript(page)).toHaveText(/System event.*Another independent turn/s);
  }
});
