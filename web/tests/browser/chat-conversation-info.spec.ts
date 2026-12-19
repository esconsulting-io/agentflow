import { expect, test, type Page, type BrowserContext } from '@playwright/test';
import { productId } from '../fixtures/sdk-agents-api';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { grantAccessToken } from './auth0-fixture';
import { connectLiveChat, waitForChatComposer } from './chat-live-fixture';

const otherId = '10000000-0000-4000-8000-000000000003';
const trigger = (page: Page) => page.getByRole('button', { name: 'Conversation info', exact: true });
const details = (page: Page) => page.getByRole('dialog', { name: 'Conversation info', exact: true });
const composer = (page: Page) => page.getByRole('textbox', { name: 'Message', exact: true });

function infoWire() {
  const wire = sdkChatApi();
  const owner = wire.base.identity.user;
  Object.assign(wire.conversations.get(savedChatId)!, {
    owner_principal: { principal_id: owner, kind: 'human', display_name: 'Alex Morgan', source: 'verified_auth', observed_at: null, profile_status: 'known' },
  });
  wire.messages.get(savedChatId)![1]!.metadata = { context_usage_percentage: 7.44 };
  const response = {
    conversation_id: savedChatId, owner_user_id: owner, total_cost_usd: '0.055',
    message_count: 8, tool_call_count: 17, artifact_count: 2, duration_seconds: 897,
  };
  const attempts: { id: string; headers: Headers; query: string }[] = [];
  const replies: (() => Promise<Response> | Response)[] = [];
  const fetcher = wire.fetcher;
  wire.fetcher = async (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    const id = url.pathname.match(/\/conversations\/([^/]+)\/info$/)?.[1];
    if (!id) return fetcher(input, init);
    attempts.push({ id, headers: new Headers(init?.headers), query: url.search });
    const next = replies.shift();
    return next ? next() : Response.json({ ...response, conversation_id: id });
  };
  return { wire, response, attempts, replyNext(...next: typeof replies) { replies.push(...next); } };
}

async function connectInfoChat(context: BrowserContext, page: Page, wire: ReturnType<typeof sdkChatApi>, scoped = false) {
  await context.route('**/api/runtime-config', async route => {
    const config = await (await route.fetch()).json();
    config.agentflow.tenantSwitching = true;
    await route.fulfill({ json: config });
  });
  const query = new URLSearchParams({ tenant: wire.base.identity.tenant, provider: 'standalone',
    ...(scoped ? { scopeType: 'product', scopeId: productId } : { scopeType: 'tenant' }) });
  return connectLiveChat(context, page, wire, '/chat/conversations?' + query);
}

async function selectOther(page: Page) {
  await page.getByRole('list', { name: 'Conversations', exact: true })
    .getByRole('button', { name: 'Other conversation', exact: true }).click();
}

test('reads diagnostics on open and renders authoritative rows without disturbing the chat draft', async ({ context, page }, testInfo) => {
  const fixture = infoWire();
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  fixture.replyNext(async () => {
    await pending;
    return Response.json(fixture.response);
  });
  const { close } = await connectInfoChat(context, page, fixture.wire, true);
  try {
    await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
    await composer(page).fill('Keep this draft');
    expect(fixture.attempts).toHaveLength(0);
    await expect(trigger(page)).toBeVisible();
    await trigger(page).press('Enter');
    await expect(details(page).getByRole('status')).toHaveText('Loading conversation info…');
    release();
    const pairs = details(page).locator('dl > div');
    await expect(pairs.locator('dt')).toHaveText(['Owner', 'Cost', 'Messages', 'Tool calls', 'Artifacts', 'Span', 'Context utilization']);
    await expect(pairs.locator('dd')).toHaveText(['Alex Morgan', '$0.06', '8', '17', '2', '14m 57s', '7.4%']);
    expect(fixture.attempts.map(({ id, query, headers }) => [
      id, query, headers.get('x-agentflow-tenant'), headers.get('X-AgentFlow-Scope-Id'),
    ])).toEqual([[savedChatId, '', fixture.wire.base.identity.tenant, productId]]);
    await page.screenshot({ path: testInfo.outputPath('conversation-info.png'), caret: 'hide' });
    await page.keyboard.press('Escape');
    await expect(details(page)).toBeHidden();
    await expect(trigger(page)).toBeFocused();
    await expect(composer(page)).toHaveText('Keep this draft');
    await trigger(page).press('Space');
    await expect(pairs.locator('dd').first()).toHaveText('Alex Morgan');
    expect(fixture.attempts).toHaveLength(2);
  } finally {
    release();
    await close();
  }
});

test('keeps conversation info unavailable to a member who can read Chat', async ({ context, page }) => {
  const fixture = infoWire();
  fixture.wire.base.identity.admin = false;
  grantAccessToken(context, { scope: 'agentflow:chat' });
  const { close } = await connectLiveChat(context, page, fixture.wire);
  try {
    await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
    await expect(trigger(page)).toHaveCount(0);
    expect(fixture.attempts).toHaveLength(0);
  } finally {
    await close();
  }
});

test('allows read-only inspection and hides the icon for a new draft', async ({ context, page }) => {
  const fixture = infoWire();
  Object.assign(fixture.wire.conversations.get(savedChatId)!, { access_level: 'viewer' });
  const { close } = await connectInfoChat(context, page, fixture.wire);
  try {
    await waitForChatComposer(page);
    await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
    await trigger(page).click();
    await expect(details(page).getByText('Alex Morgan')).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(details(page)).toBeHidden();
    const create = page.getByRole('button', { name: 'New conversation', exact: true });
    const back = page.getByRole('button', { name: 'Back to chats', exact: true });
    await expect(create.or(back).first()).toBeVisible();
    if (!await create.isVisible()) await back.click();
    await create.click();
    await expect(page.getByRole('heading', { name: 'New conversation', exact: true })).toBeVisible();
    await expect(trigger(page)).toHaveCount(0);
    expect(fixture.attempts).toHaveLength(1);
  } finally {
    await close();
  }
});

test('retries an unavailable read and preserves zeros and unknown owner fallback', async ({ context, page }) => {
  const fixture = infoWire();
  Object.assign(fixture.response, { owner_user_id: 'unresolved-owner', total_cost_usd: '0.00', message_count: 0,
    tool_call_count: 0, artifact_count: 0, duration_seconds: 0 });
  fixture.wire.messages.get(savedChatId)![1]!.metadata = {};
  fixture.replyNext(() => Response.json({ ...fixture.response, conversation_id: otherId }));
  const { close } = await connectInfoChat(context, page, fixture.wire);
  try {
    await trigger(page).click();
    await expect(details(page).getByRole('alert')).toHaveText('Couldn’t load conversation info.');
    await expect(details(page).getByText('Alex Morgan')).toHaveCount(0);
    await details(page).getByRole('button', { name: 'Try again' }).click();
    await expect(details(page).locator('dd')).toHaveText(['Unknown owner', '$0.00', '0', '0', '0', '0s']);
    await expect(details(page).getByText('Context utilization')).toHaveCount(0);
    expect(fixture.attempts).toHaveLength(2);
  } finally {
    await close();
  }
});

test('retries one transient failure automatically and offers an inline retry if it persists', async ({ context, page }) => {
  const fixture = infoWire();
  const unavailable = () => Response.json({ detail: 'Service temporarily unavailable' }, { status: 503 });
  fixture.replyNext(unavailable);
  const { close } = await connectInfoChat(context, page, fixture.wire);
  try {
    await trigger(page).click();
    await expect(details(page).getByText('Alex Morgan')).toBeVisible();
    await expect(details(page).getByRole('alert')).toHaveCount(0);
    expect(fixture.attempts).toHaveLength(2);
    await page.keyboard.press('Escape');
    await expect(details(page)).toBeHidden();

    fixture.replyNext(unavailable, unavailable);
    await trigger(page).click();
    const alert = details(page).locator('acorn-inline-alert');
    await expect(alert.getByRole('alert')).toHaveText('Couldn’t load conversation info.');
    expect(fixture.attempts).toHaveLength(4);
    await alert.getByRole('button', { name: 'Try again' }).press('Enter');
    await expect(details(page).getByText('Alex Morgan')).toBeVisible();
    await expect(alert).toBeHidden();
    expect(fixture.attempts).toHaveLength(5);
    await expect(page.getByText('My saved answer')).toBeVisible();
  } finally {
    await close();
  }
});

test('discards a pending result when switching conversations', async ({ context, page }) => {
  const fixture = infoWire();
  fixture.wire.conversations.set(otherId, { ...fixture.wire.conversations.get(savedChatId)!, id: otherId, title: 'Other conversation' });
  fixture.wire.messages.set(otherId, [{ id: 'other-answer', role: 'assistant', content: 'Second conversation reply.' }]);
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  fixture.replyNext(async () => {
    await pending;
    return Response.json({ ...fixture.response, message_count: 999 });
  });
  await page.setViewportSize({ width: 1500, height: 900 });
  const { close } = await connectInfoChat(context, page, fixture.wire);
  try {
    await trigger(page).click();
    await expect.poll(() => fixture.attempts.length).toBe(1);
    await selectOther(page);
    await expect(details(page)).toBeHidden();
    await expect(page.getByText('Second conversation reply.')).toBeVisible();
    release();
    await trigger(page).click();
    await expect(details(page).locator('dd').nth(2)).toHaveText('8');
    expect(fixture.attempts.map(attempt => attempt.id)).toEqual([savedChatId, otherId]);
  } finally {
    release();
    await close();
  }
});

test('refreshes once after a followed turn settles and keeps prior values until then', async ({ context, page }) => {
  const fixture = infoWire();
  const conversation = fixture.wire.conversations.get(savedChatId)!;
  Object.assign(conversation, { has_active_generation: true, latest_run_status: 'running' });
  const stream = fixture.wire.followSaved(savedChatId);
  let releaseRefresh!: () => void;
  const refreshing = new Promise<void>(resolve => { releaseRefresh = resolve; });
  const { close } = await connectInfoChat(context, page, fixture.wire);
  try {
    await expect.poll(stream.connected).toBe(1);
    await trigger(page).click();
    await expect(details(page).getByText('7.4%', { exact: true })).toBeVisible();
    const reply = { id: 'live-answer', role: 'assistant', content: 'Followed reply in progress.', status: 'running',
      metadata: { context_usage_percentage: 38.2 } };
    fixture.wire.messages.get(savedChatId)!.push(reply);
    stream.publish();
    await expect(page.getByText(reply.content, { exact: true })).toBeVisible();
    await expect(details(page).getByText('7.4%', { exact: true })).toBeVisible();
    expect(fixture.attempts).toHaveLength(1);
    Object.assign(reply, { status: 'completed', content: 'Followed reply complete.', metadata: { context_usage_percentage: 125.1 } });
    Object.assign(conversation, { has_active_generation: false, latest_run_status: 'completed' });
    fixture.response.message_count = 9;
    fixture.replyNext(async () => {
      await refreshing;
      return Response.json(fixture.response);
    });
    stream.publish();
    await expect(details(page).locator('dl')).toHaveAttribute('aria-busy', 'true');
    await expect(details(page).getByText('7.4%', { exact: true })).toBeVisible();
    releaseRefresh();
    await expect(details(page).locator('dd').nth(2)).toHaveText('9');
    await expect(details(page).getByText('100%', { exact: true })).toBeVisible();
    expect(fixture.attempts).toHaveLength(2);
  } finally {
    releaseRefresh();
    await close();
  }
});

test('uses the saved ID after creating a chat and refreshes the open popover after a local turn', async ({ context, page }) => {
  const fixture = infoWire();
  const { close } = await connectInfoChat(context, page, fixture.wire);
  try {
    await page.getByRole('button', { name: 'New conversation', exact: true }).click();
    await expect(trigger(page)).toHaveCount(0);
    await composer(page).fill('Start a saved conversation');
    await composer(page).press('Enter');
    await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
    const [createdId] = [...fixture.wire.conversations.keys()].filter(id => id !== savedChatId);
    expect(createdId).toBeTruthy();
    fixture.replyNext(() => Response.json({ ...fixture.response, conversation_id: createdId, owner_user_id: null }));
    await trigger(page).click();
    await expect(details(page).locator('dd').first()).toHaveText('—');
    expect(fixture.attempts[0]?.id).toBe(createdId);

    await page.keyboard.press('Escape');
    fixture.wire.answer('The next answer is saved.');
    fixture.wire.hold();
    await composer(page).fill('Continue this saved conversation');
    await composer(page).press('Enter');
    await fixture.wire.streamStarted;
    await trigger(page).click();
    await expect(details(page).locator('dd').nth(2)).toHaveText('8');
    fixture.response.message_count = 21;
    for (let index = 0; index < 4; index++) fixture.wire.advance();
    await expect(page.getByText('The next answer is saved.', { exact: true })).toBeVisible();
    await expect(details(page).locator('dd').nth(2)).toHaveText('21');
    expect(fixture.attempts.map(attempt => attempt.id)).toEqual([createdId, createdId, createdId]);
  } finally {
    await close();
  }
});

for (const code of [403, 404, 401]) {
  test(`handles diagnostics HTTP ${code} with the appropriate access boundary`, async ({ context, page }) => {
    const fixture = infoWire();
    fixture.replyNext(() => Response.json({ detail: 'Synthetic authorization response' }, { status: code }));
    const { close } = await connectInfoChat(context, page, fixture.wire);
    try {
      await trigger(page).click();
      await expect(trigger(page)).toHaveCount(0);
      await expect(details(page)).toBeHidden();
      if (code === 401) {
        await expect(page.getByRole('alert').filter({ hasText: 'The Chat session changed. Sign in again.' }).first()).toBeVisible();
        await expect(page.getByText('My saved answer', { exact: true })).toHaveCount(0);
      } else {
        await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
      }
      expect(fixture.attempts).toHaveLength(1);
    } finally {
      await close();
    }
  });
}
