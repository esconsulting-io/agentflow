import { expect, test, type Page } from '@playwright/test';
import { artifactTypeWire, artifactWire } from '../fixtures/sdk3-contract';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat, waitForChatComposer } from './chat-live-fixture';

const first = { id: 'renewal-email', title: 'Renewal follow-up' };
const second = { id: 'contract-email', title: 'Contract reminder' };
const route = '/api/v1/conversations/' + savedChatId;

function reviewFixture() {
  const wire = sdkChatApi();
  const fetch = wire.fetcher;
  wire.fetcher = (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    if (url.pathname.endsWith('/api/v1/artifact-types')) {
      return Promise.resolve(Response.json([artifactTypeWire({
        id: 'draft-email-type', name: 'draft_email', source: 'system',
        render_spec: undefined, example_content: undefined,
      })]));
    }
    return fetch(input, init);
  };
  const timestamp = '2026-11-23T12:00:00Z';
  for (const artifact of [first, second]) {
    wire.markers.set('review-' + artifact.id, {
      id: 'review-' + artifact.id, conversation_id: savedChatId, user_id: null,
      kind: 'needs_review', state: 'active', source_type: 'artifact', source_id: artifact.id,
      value: { artifact_type: 'draft_email', title: artifact.title, source_message_id: 'saved-answer',
        preview: { title: artifact.title, subtitle: 'To finance@example.test' } },
      created_at: timestamp, updated_at: timestamp, resolved_at: null,
    });
    wire.artifacts.set(artifact.id, {
      id: artifact.id, conversation_id: savedChatId, artifact_type: 'draft_email',
      content: { title: artifact.title, body: 'Please review the contract dates.' }, state: { status: 'draft' },
    });
  }
  wire.messages.set(savedChatId, [
    { id: 'saved-user', role: 'user', content: 'Draft two follow-up emails.' },
    { id: 'saved-answer', role: 'assistant', content: 'Here are the drafts.',
      artifact_refs: [first, second].map(artifact => ({
        artifact_id: artifact.id, artifact_type: 'draft_email', title: artifact.title, status_label: 'Draft',
      })) },
  ]);
  return wire;
}

const conversationBadge = (page: Page) => page.locator('acorn-conversation-list').getByText('Needs Review', { exact: true });
const card = (page: Page, artifact: typeof first) => page.locator('[data-acorn-artifact-card]').and(page.getByRole('group', { name: artifact.title, exact: true }));
const dismiss = (page: Page, artifact: typeof first) => card(page, artifact).getByRole('button', { name: 'Dismiss review alert for ' + artifact.title });
const summary = (page: Page, name: string) => page.locator('[data-acorn-chat-attention]').locator('summary, button').filter({ hasText: name, visible: true });

test('dismissing one artifact updates the card and banner and keeps the row flagged for the remaining review', async ({ context, page }) => {
  const wire = reviewFixture();
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await expect(conversationBadge(page)).toBeVisible();
    await expect(summary(page, '2 reviews need attention')).toBeVisible();
    const editor = page.getByRole('textbox', { name: 'Message', exact: true });
    await editor.fill('Keep this unsent.');
    await expect(card(page, first)).toHaveAccessibleDescription('Needs review');
    await expect(card(page, second)).toHaveAccessibleDescription('Needs review');
    await dismiss(page, first).click();

    await expect(conversationBadge(page)).toBeVisible();
    await expect(summary(page, 'Needs review: Contract reminder')).toBeVisible();
    await expect(card(page, first)).not.toHaveAccessibleDescription('Needs review');
    await expect(card(page, second)).toHaveAccessibleDescription('Needs review');
    await expect(dismiss(page, first)).toHaveCount(0);
    await expect(card(page, first).getByText('Draft', { exact: true })).toBeVisible();
    await expect(summary(page, '2 reviews need attention')).toHaveCount(0);
    await expect(editor).toHaveText('Keep this unsent.');
    expect(wire.calls.filter(call => call.method === 'POST' && call.path.includes('/markers/')).map(call => call.path))
      .toEqual([route + '/markers/review-renewal-email/resolve']);
  } finally {
    await close();
  }
});

test('dismissing all items clears the row, banner and cards and survives reload', async ({ context, page }) => {
  const wire = reviewFixture();
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await expect(conversationBadge(page)).toBeVisible();
    const multiple = summary(page, '2 reviews need attention');
    const disclosure = page.locator('[data-acorn-chat-attention] acorn-disclosure');
    await expect(disclosure).not.toHaveAttribute('open');
    await multiple.press('Enter');
    await expect(disclosure).toHaveAttribute('open', '');
    const jump = page.getByRole('button', { name: 'Needs review: Contract reminder', exact: true });
    await jump.press('Enter');
    await expect(page.getByRole('button', { name: 'Close artifact', exact: true })).toBeVisible();
    await expect(page.locator('acorn-generic-artifact-reader').getByText('Please review the contract dates.', { exact: true })).toBeVisible();
    await expect(card(page, second)).toHaveAccessibleDescription('Needs review');
    expect(wire.calls.filter(call => call.path.endsWith('/attention/dismiss') || call.path.endsWith('/resolve'))).toHaveLength(0);

    await page.getByRole('button', { name: 'Dismiss all', exact: true }).click();
    await expect(conversationBadge(page)).toHaveCount(0);
    await expect(multiple).toHaveCount(0);
    for (const artifact of [first, second]) {
      await expect(card(page, artifact)).toBeVisible();
      await expect(card(page, artifact)).not.toHaveAccessibleDescription('Needs review');
      await expect(card(page, artifact).getByText('Draft', { exact: true })).toBeVisible();
      await expect(dismiss(page, artifact)).toHaveCount(0);
    }
    const writes = wire.calls.filter(call => call.method === 'POST' && call.path === route + '/attention/dismiss');
    expect(writes.map(call => (call.body.marker_ids as string[]).toSorted()))
      .toEqual([['review-contract-email', 'review-renewal-email']]);
    expect([...wire.markers.values()].map(marker => marker.state)).toEqual(['resolved', 'resolved']);

    await page.reload();
    await expect(card(page, second)).toBeVisible();
    await expect(conversationBadge(page)).toHaveCount(0);
    await expect(multiple).toHaveCount(0);
    await expect(card(page, second)).not.toHaveAccessibleDescription('Needs review');
  } finally {
    await close();
  }
});

test('dismissing the displayed batch leaves new attention and promotes the remaining reply status', async ({ context, page }) => {
  const wire = reviewFixture();
  const review = wire.markers.get('review-' + first.id)!;
  wire.markers.set('reply', { ...review, id: 'reply', kind: 'needs_reply', source_type: 'question_request', source_id: 'question' });
  wire.markers.set('approval', { ...review, id: 'approval', kind: 'needs_approval' });
  wire.conversations.get(savedChatId)!.latest_run_status = 'waiting_for_user';
  wire.followSaved(savedChatId);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const list = page.locator('acorn-conversation-list');
    await expect(list.getByText('Needs Approval', { exact: true })).toBeVisible();
    await expect(summary(page, '1 approval and 2 reviews need attention')).toBeVisible();
    await expect(card(page, first)).toHaveAccessibleDescription('Needs approval');
    await card(page, first).getByRole('button', { name: 'Dismiss approval alert for ' + first.title }).click();
    await expect(list.getByText('Needs Reply', { exact: true })).toBeVisible();
    await expect(card(page, first)).toHaveAccessibleDescription('Needs review');
    await expect(summary(page, '2 reviews need attention')).toBeVisible();

    const newcomer = 'review-new';
    await page.route('**/attention/dismiss', async request => {
      wire.markers.set(newcomer, { ...review, id: newcomer, source_id: second.id,
        value: { artifact_type: 'draft_email', title: second.title } });
      const post = request.request();
      const response = await wire.fetcher(post.url(), { method: post.method(), body: post.postDataBuffer() as BodyInit | null });
      await request.fulfill({ status: response.status, json: await response.json() });
    }, { times: 1 });
    await page.getByRole('button', { name: 'Dismiss all', exact: true }).click();
    await expect(summary(page, 'Needs review: Contract reminder')).toBeVisible();
    await expect(card(page, first)).not.toHaveAccessibleDescription('Needs review');
    await expect(card(page, second)).toHaveAccessibleDescription('Needs review');
    await expect(list.getByText('Needs Reply', { exact: true })).toBeVisible();
    expect(wire.markers.get(newcomer)?.state).toBe('active');
    expect(wire.markers.get('reply')?.state).toBe('active');
    await page.getByRole('button', { name: 'Dismiss', exact: true }).click();
    await expect(summary(page, 'Needs review: Contract reminder')).toHaveCount(0);
    await expect(list.getByText('Needs Reply', { exact: true })).toBeVisible();
  } finally {
    await close();
  }
});

test('a lost dismissal keeps reminders until a scoped read confirms the write', async ({ context, page }) => {
  const wire = reviewFixture();
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await expect(summary(page, '2 reviews need attention')).toBeVisible();
    wire.failures.set('GET ' + route + '/markers', 503);
    await page.route('**/attention/dismiss', async request => {
      const post = request.request();
      await wire.fetcher(post.url(), { method: post.method(), body: post.postDataBuffer() as BodyInit | null });
      await request.abort('failed');
    }, { times: 1 });
    await page.getByRole('button', { name: 'Dismiss all', exact: true }).click();
    const check = page.getByRole('button', { name: 'Check dismissal', exact: true });
    await expect(check).toBeVisible();
    await expect(conversationBadge(page)).toBeVisible();
    await expect(card(page, first)).toHaveAccessibleDescription('Needs review');
    await expect(dismiss(page, first)).toHaveCount(0);
    expect(wire.calls.filter(call => call.method === 'GET' && call.path === route + '/markers')).toHaveLength(2);

    wire.failures.delete('GET ' + route + '/markers');
    await check.press('Enter');
    await expect(check).toHaveCount(0);
    await expect(conversationBadge(page)).toHaveCount(0);
    await expect(summary(page, '2 reviews need attention')).toHaveCount(0);
    await expect(card(page, first)).not.toHaveAccessibleDescription('Needs review');
    await expect(page.getByRole('textbox', { name: 'Message', exact: true })).toBeFocused();
    expect(wire.calls.filter(call => call.method === 'POST' && call.path === route + '/attention/dismiss')).toHaveLength(1);
  } finally {
    await close();
  }
});

test('a later edit can restore a dismissed review with the same marker ID', async ({ context, page }) => {
  const wire = reviewFixture();
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await waitForChatComposer(page);
    await expect(summary(page, '2 reviews need attention')).toBeVisible();
    await dismiss(page, first).click();
    await expect(summary(page, 'Needs review: Contract reminder')).toBeVisible();
    const id = 'review-' + first.id;
    const resolved = wire.markers.get(id)!;
    wire.markers.set(id, { ...resolved, state: 'active', resolved_at: null,
      updated_at: new Date(Date.parse(String(resolved.updated_at)) + 1000).toISOString() });
    await page.getByRole('button', { name: 'New conversation', exact: true }).click();
    await page.getByRole('button', { name: 'Saved conversation', exact: true }).click();
    await expect(summary(page, '2 reviews need attention')).toBeVisible();
    await expect(card(page, first)).toHaveAccessibleDescription('Needs review');
    await expect(conversationBadge(page)).toBeVisible();
  } finally {
    await close();
  }
});

test('an embedded viewer can reach a review in a narrow conversation without dismissing it', async ({ page }) => {
  const wire = reviewFixture();
  wire.conversations.get(savedChatId)!.access_level = 'viewer';
  wire.markers.delete('review-' + first.id);
  await page.setViewportSize({ width: 390, height: 700 });
  await page.route('**/fixture-sdk/api/v1/**', async route => {
    const request = route.request();
    const response = await wire.fetcher(request.url(), { method: request.method(), body: request.postDataBuffer() as BodyInit | null });
    await route.fulfill({ status: response.status, json: await response.json() });
  });
  await page.goto('/tests/browser/fixtures/agentflow-conversation.html?' + new URLSearchParams({
    conversation: savedChatId, tenant: wire.base.identity.tenant,
  }));
  const attention = summary(page, 'Needs review: Contract reminder');
  await expect(attention).toBeInViewport();
  await expect(card(page, second).getByText('Needs review', { exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Dismiss', exact: true })).toHaveCount(0);
  await expect(dismiss(page, second)).toHaveCount(0);
  await attention.press('Enter');
  await expect(page.getByRole('heading', { name: second.title, exact: true })).toBeFocused();
  expect(wire.calls.filter(call => call.method === 'POST')).toHaveLength(0);
});

test('viewing a canvas persists its activity and clears configured review attention', async ({ context, page }) => {
  const wire = reviewFixture();
  const marker = wire.markers.get('review-' + first.id)!;
  wire.markers.clear();
  wire.markers.set('review-canvas', { ...marker, id: 'review-canvas', source_id: 'canvas',
    value: { artifact_type: 'html_canvas', title: 'Review canvas', review_resolves_on: ['viewed'] } });
  wire.artifacts.set('canvas', { id: 'canvas', conversation_id: savedChatId, artifact_type: 'html_canvas',
    content: { title: 'Review canvas', html: '<p>Quarterly overview</p>' }, state: { stream_status: 'ready' } });
  wire.messages.get(savedChatId)![1]!.artifact_refs = [{
    artifact_id: 'canvas', artifact_type: 'html_canvas', title: 'Review canvas',
  }];
  await page.route('**/artifacts/canvas/action', async route => {
    await route.fulfill({ status: 400, json: { detail: 'HTML canvas has no event actions.' } });
  });
  let rejectStateWrite = true;
  await page.route('**/artifacts/canvas/state', async route => {
    expect(route.request().method()).toBe('PATCH');
    const { state } = route.request().postDataJSON();
    expect(state).toEqual({ viewed: true, viewed_at: expect.any(String) });
    expect(new Date(state.viewed_at).toISOString()).toBe(state.viewed_at);
    if (rejectStateWrite) {
      await route.fulfill({ status: 400, json: { detail: 'The activity update was rejected.' } });
      return;
    }
    const artifact = wire.artifacts.get('canvas')!;
    const saved = { ...artifact, state: { ...(artifact.state as Record<string, unknown>), ...state } };
    wire.artifacts.set('canvas', saved);
    wire.markers.set('review-canvas', { ...wire.markers.get('review-canvas'), state: 'resolved',
      updated_at: state.viewed_at, resolved_at: state.viewed_at });
    await route.fulfill({ json: artifactWire({ ...saved, resolved_review_marker_id: 'review-canvas' }) });
  });
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await expect(conversationBadge(page)).toBeVisible();
    await expect(summary(page, 'Needs review: Review canvas')).toBeVisible();
    await page.getByRole('button', { name: 'Expand HTML canvas', exact: true }).press('Enter');
    await expect(page.getByRole('button', { name: 'Close HTML canvas', exact: true })).toBeVisible();
    const retry = page.getByRole('button', { name: 'Retry status update', exact: true });
    await expect(retry).toBeVisible();
    expect(wire.artifacts.get('canvas')?.state).toEqual({ stream_status: 'ready' });
    rejectStateWrite = false;
    const [savedResponse] = await Promise.all([
      page.waitForResponse(response => response.request().method() === 'PATCH' &&
        new URL(response.url()).pathname.endsWith('/artifacts/canvas/state') && response.ok()),
      retry.click(),
    ]);
    await savedResponse.finished();
    await expect.poll(() => wire.artifacts.get('canvas')?.state).toMatchObject({ stream_status: 'ready', viewed: true });
    await expect(retry).toHaveCount(0);
    await expect(conversationBadge(page)).toHaveCount(0);
    await expect(summary(page, 'Needs review: Review canvas')).toHaveCount(0);
    await page.getByRole('button', { name: 'Close HTML canvas', exact: true }).press('Escape');
    await expect(page.getByRole('button', { name: 'Expand HTML canvas', exact: true })).toBeVisible();
    expect(wire.calls.some(call => call.path.endsWith('/resolve') || call.path.endsWith('/attention/dismiss'))).toBe(false);
  } finally {
    await close();
  }
});
