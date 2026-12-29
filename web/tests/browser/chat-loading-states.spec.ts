import { readFile } from 'node:fs/promises';
import { expect, test, type Locator, type Page } from '@playwright/test';
import { openChatAttachmentFileChooser } from './upload-dialogs';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat } from './chat-live-fixture';

type ChatApi = ReturnType<typeof sdkChatApi>;
const spinner = 'acorn-loading-indicator';
const composer = (page: Page) => page.locator('acorn-composer:visible');
const transcript = (page: Page) => page.getByRole('list', { name: 'Conversation messages', exact: true });
const savedAnswer = (page: Page) => transcript(page).getByText('My saved answer', { exact: true });
const isConversationList = (url: URL) => url.pathname.endsWith('/api/v1/conversations');

function hold(wire: ChatApi, matches: (url: URL, method?: string) => boolean) {
  const fetcher = wire.fetcher;
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  wire.fetcher = async (input, init) => {
    if (matches(new URL(input instanceof Request ? input.url : input), init?.method)) await pending;
    return fetcher(input, init);
  };
  return release;
}

test('saved conversations load when the agent catalog includes deletion permissions', async ({context, page}) => {
  const wire = sdkChatApi();
  const fetcher = wire.fetcher;
  wire.fetcher = async (input, init) => {
    const response = await fetcher(input, init);
    const url = new URL(input instanceof Request ? input.url : input);
    if (!url.pathname.endsWith('/api/v1/agents') || !response.ok) return response;
    const agents: Array<Record<string, unknown>> = await response.json();
    return Response.json(agents.map(agent => ({...agent, deletable: false})));
  };
  const {close} = await connectLiveChat(context, page, wire);
  try {
    const history = page.getByRole('list', {name: 'Conversations', exact: true});
    await expect(history.getByRole('button', {name: 'Saved conversation', exact: true})).toBeVisible();
    await expect(savedAnswer(page)).toBeVisible();
  } finally {
    await close();
  }
});

test('conversation list and cold history own their spinners', async ({context, page}, info) => {
  await page.setViewportSize({width: 1440, height: 900});
  const wire = sdkChatApi();
  const releaseList = hold(wire, isConversationList);
  const releaseHistory = hold(wire, url => url.pathname.endsWith(`/api/v1/conversations/${savedChatId}/timeline`));
  const {close} = await connectLiveChat(context, page, wire, '/configuration/agents');
  let releaseStyles!: () => void;
  const stylesPending = new Promise<void>(resolve => { releaseStyles = resolve; });
  try {
    const chatLink = page.getByRole('link', {name: 'Chat', exact: true});
    await expect(chatLink).toBeVisible();
    const elementsStyles = await readFile(new URL(import.meta.resolve('@es-agentflow/acorn-ui-elements/styles.css')));
    let shadowStylesRequested = false;
    await page.route(/\/assets\/styles-[\w-]+\.css$/, async route => {
      const response = await route.fetch();
      if ((await response.body()).equals(elementsStyles)) {
        shadowStylesRequested = true;
        await stylesPending;
      }
      await route.fulfill({response});
    });
    const documents: string[] = [];
    page.on('request', request => {
      if (request.resourceType() === 'document') documents.push(new URL(request.url()).pathname);
    });
    await chatLink.click();
    await expect.poll(() => shadowStylesRequested).toBe(true);

    const conversationList = page.locator('acorn-conversation-list');
    const icon = conversationList.locator('[data-acorn-search-icon] > svg');
    const list = conversationList.getByRole('status').filter({hasText: 'Loading conversations…'});
    await expect(list.locator(spinner)).toBeVisible();
    const loadingSidebar = await conversationList.boundingBox();
    const iconBeforeStyles = await icon.evaluate(element => {
      const {width, height} = element.getBoundingClientRect();
      return {width, height};
    });
    expect.soft(iconBeforeStyles).toEqual({width: 14, height: 14});
    await expect.soft(icon).toBeHidden();
    await page.screenshot({path: info.outputPath('conversation-list-before-search-styles.png')});
    releaseStyles();
    await expect(conversationList.getByRole('searchbox', {name: 'Search conversations'})).toBeVisible();
    await expect(icon).toBeVisible();
    expect.soft((await conversationList.boundingBox())?.width).toBe(loadingSidebar?.width);
    await page.screenshot({path: info.outputPath('conversation-list-loading.png')});
    releaseList();

    const history = transcript(page).getByRole('status').filter({hasText: 'Loading conversation…'});
    await expect(history.locator(spinner)).toBeVisible();
    expect.soft((await conversationList.boundingBox())?.width).toBe(loadingSidebar?.width);
    await expect(history.locator('..')).toHaveAttribute('data-centered', '');
    await expect(page.getByText('Loading conversation…', {exact: true}).filter({visible: true})).toHaveCount(1);
    await expect(composer(page).getByRole('textbox', {name: 'Message'})).toHaveAccessibleDescription('Loading conversation…');
    await expect(composer(page).getByRole('button', {name: 'Send', exact: true})).toBeDisabled();
    await expect(composer(page).locator('.acorn-composer-status')).toBeHidden();
    const scroller = page.locator('acorn-message-scroller:visible');
    await expect.poll(async () => {
      const region = await scroller.boundingBox(), label = await history.boundingBox();
      return region && label ? Math.abs(region.y + region.height / 2 - label.y - label.height / 2) : Infinity;
    }).toBeLessThanOrEqual(16);
    await page.screenshot({path: info.outputPath('conversation-history-loading.png')});

    releaseHistory();
    await expect(savedAnswer(page)).toBeVisible();
    expect((await conversationList.boundingBox())?.width).toBe(loadingSidebar?.width);
    expect(documents).toEqual([]);
    await expect(history).toBeHidden();
    await expect(composer(page).getByRole('textbox', {name: 'Message'})).not.toHaveAccessibleDescription('Loading conversation…');
  } finally {
    releaseStyles();
    releaseList();
    releaseHistory();
    await close();
  }
});

test('a conversation list failure keeps retry beside the error in the sidebar', async ({context, page}, info) => {
  await page.setViewportSize({width: 1440, height: 900});
  const wire = sdkChatApi();
  const fetcher = wire.fetcher;
  let unavailable = true;
  wire.fetcher = (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    if (unavailable && isConversationList(url)) {
      return Promise.resolve(Response.json({detail: 'Conversations temporarily unavailable'}, {status: 503}));
    }
    return fetcher(input, init);
  };
  const {close} = await connectLiveChat(context, page, wire, '/configuration/agents');
  try {
    await page.getByRole('link', {name: 'Chat', exact: true}).click();
    const list = page.locator('acorn-conversation-list');
    const error = list.locator('acorn-empty-state[slot=error]');
    const retry = error.getByRole('button', {name: 'Retry loading conversations', exact: true});
    await expect(retry).toBeVisible();
    await expect(error.getByRole('alert')).toHaveText('Couldn’t load your conversations.');
    await page.screenshot({path: info.outputPath('conversation-list-recovery.png')});
    unavailable = false;
    await retry.press('Enter');
    await expect(list.getByRole('searchbox', {name: 'Search conversations'})).toBeFocused();
    await expect(savedAnswer(page)).toBeVisible();
    await expect(error).toBeHidden();
  } finally {
    await close();
  }
});

test('a conversation read failure keeps retry with the transcript and recovers the same chat', async ({context, page}, info) => {
  await page.setViewportSize({width: 1440, height: 900});
  const wire = sdkChatApi();
  const request = `GET /api/v1/conversations/${savedChatId}`;
  wire.failures.set(request, 503);
  const {close} = await connectLiveChat(context, page, wire);
  try {
    const row = page.getByRole('list', {name: 'Conversations', exact: true})
      .getByRole('button', {name: 'Saved conversation', exact: true});
    const message = page.getByRole('alert').filter({hasText: 'Couldn’t load this conversation.'});
    const error = page.locator('acorn-empty-state').filter({has: message});
    const retry = error.getByRole('button', {name: 'Retry loading conversation', exact: true});
    await expect(row).toBeVisible();
    await expect(retry).toBeVisible();
    await expect(savedAnswer(page)).toBeHidden();
    await page.screenshot({path: info.outputPath('conversation-transcript-recovery.png')});

    wire.failures.delete(request);
    await retry.press('Enter');
    await expect(savedAnswer(page)).toBeVisible();
    await expect(retry).toBeHidden();
    await expect(row).toBeVisible();
  } finally {
    await close();
  }
});

test('searching saved chats preserves typing and focus while the list loads', async ({context, page}, info) => {
  const wire = sdkChatApi();
  const {close} = await connectLiveChat(context, page, wire);
  let release: (() => void) | undefined;
  try {
    await expect(savedAnswer(page)).toBeVisible();
    release = hold(wire, isConversationList);
    const input = page.getByRole('searchbox', {name: 'Search conversations', exact: true});
    await input.click();
    await page.keyboard.type('S');
    const list = page.locator('acorn-conversation-list');
    const search = list.getByRole('status').filter({hasText: 'Searching saved chats…'});
    await expect(search.locator(spinner)).toBeVisible();
    await expect(savedAnswer(page)).toBeVisible();
    await expect(composer(page).locator('.acorn-composer-status')).toBeHidden();
    await page.screenshot({path: info.outputPath('search-saved-chats-loading.png')});
    await page.keyboard.type('aved');
    await expect(input).toBeFocused();
    await expect(input).toHaveValue('Saved');
    release();
    await expect(search).toBeHidden();
    await expect(list.getByRole('button', {name: 'Saved conversation', exact: true})).toBeVisible();
    await expect(input).toBeFocused();
    await page.keyboard.press('ArrowLeft');
    await page.keyboard.press('Backspace');
    await expect(input).toHaveValue('Savd');
    await expect(list.getByText('No conversations match your search.', {exact: true})).toBeVisible();
    await page.keyboard.type('e');
    await expect(input).toHaveValue('Saved');
    await expect(list.getByRole('button', {name: 'Saved conversation', exact: true})).toBeVisible();
  } finally {
    release?.();
    await close();
  }
});

test('loading and retrying older conversations keeps the current conversation visible', async ({ context, page }, info) => {
  await page.setViewportSize({ width: 1280, height: 540 });
  const wire = sdkChatApi();
  const saved = wire.conversations.get(savedChatId)!;
  for (let index = 0; index < 24; index++) {
    const id = crypto.randomUUID();
    wire.conversations.set(id, { ...saved, id, title: `Planning discussion ${index + 1}` });
  }
  const more = { ...saved, id: '10000000-0000-4000-8000-000000000005', title: 'Earlier conversation' };
  const fetcher = wire.fetcher;
  let requests = 0;
  wire.fetcher = async (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    if (!isConversationList(url) || init?.method !== 'GET') return fetcher(input, init);
    if (!url.searchParams.get('cursor')) return Response.json({ conversations: [...wire.conversations.values()], next_cursor: 'older', has_more: true });
    requests++;
    if (requests === 1) return Response.json({ detail: 'Older conversations are unavailable' }, { status: 400 });
    return Response.json({ conversations: [more], next_cursor: null, has_more: false });
  };
  const release = hold(wire, url => isConversationList(url) && url.searchParams.has('cursor'));
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await expect(savedAnswer(page)).toBeVisible();
    const list = page.locator('acorn-conversation-list');
    const selected = list.getByRole('button', { name: 'Saved conversation', exact: true });
    const earlier = list.getByRole('button', { name: 'Earlier conversation', exact: true });
    await expect(earlier).toHaveCount(0);
    await selected.hover();
    await page.mouse.wheel(0, 2000);
    const pending = list.getByRole('status').filter({ hasText: 'Loading older conversations…' });
    await expect(pending.locator(spinner)).toBeVisible();
    await page.mouse.wheel(0, 2000);
    await expect(selected).toBeAttached();
    await expect(savedAnswer(page)).toBeVisible();
    await page.screenshot({ path: info.outputPath('conversation-pagination-loading.png') });
    release();
    const error = list.locator('[slot=pagination] acorn-empty-state');
    const retry = error.getByRole('button', { name: 'Try again', exact: true });
    await expect(retry).toBeVisible();
    await expect(error.getByRole('alert')).toHaveText('Couldn’t load older conversations.');
    await expect(pending).toHaveCount(0);
    await expect(savedAnswer(page)).toBeVisible();
    expect(requests).toBe(1);
    await page.screenshot({ path: info.outputPath('conversation-pagination-error.png') });
    await retry.focus();
    await retry.press('Enter');
    await expect(earlier).toBeAttached();
    await expect(error).toBeHidden();
    await expect(savedAnswer(page)).toBeVisible();
    expect(requests).toBe(2);
  } finally {
    release();
    await close();
  }
});

test('mention and attachment spinners stay inside their own surfaces', async ({context, page}, info) => {
  const wire = sdkChatApi();
  wire.enableAttachments();
  const releaseMention = hold(wire, url => /mention[-_]types|manifest/.test(url.pathname));
  const releaseUpload = hold(wire, (url, method) => method === 'POST' && url.pathname.endsWith('/attachments'));
  const {close} = await connectLiveChat(context, page, wire);
  try {
    await expect(savedAnswer(page)).toBeVisible();
    const add = composer(page).getByRole('button', {name: 'Add to message', exact: true});
    await add.click();
    await composer(page).getByRole('menuitem', {name: 'Mention', exact: true}).click();
    const options = page.locator('[data-acorn-combobox-message]:visible');
    await expect(options).toHaveText('Loading options…');
    await expect(options.locator(spinner)).toBeVisible();
    await expect(composer(page).locator('.acorn-composer-status')).toBeHidden();
    await page.screenshot({path: info.outputPath('mention-options-loading.png')});
    await composer(page).getByRole('textbox', {name: 'Message'}).press('Escape');
    releaseMention();
    await expect(options).toBeHidden();

    await composer(page).getByRole('textbox', {name: 'Message'}).fill('Review the launch notes.');
    await add.click();
    const fileChooser = await openChatAttachmentFileChooser(page);
    await fileChooser.setFiles({name: 'launch-notes.txt', mimeType: 'text/plain', buffer: Buffer.from('Launch notes')});
    const item = composer(page).locator('acorn-attachment-picker li').filter({hasText: 'launch-notes.txt'});
    const expectInCorner = async (action: Locator) => {
      const actionBox = (await action.boundingBox())!;
      const tileBox = (await item.boundingBox())!;
      expect(actionBox.y + actionBox.height / 2 - tileBox.y).toBeCloseTo(17, 0);
      expect(tileBox.x + tileBox.width - (actionBox.x + actionBox.width / 2)).toBeCloseTo(17, 0);
    };
    const indicator = item.locator(spinner);
    const meta = item.locator('[data-acorn-attachment-picker-meta]');
    await expect(indicator).toBeVisible();
    await expect(item.locator('acorn-loading-indicator:visible')).toHaveCount(1);
    const thumbnail = item.locator('img[data-acorn-file-image]');
    await expect(thumbnail).toBeVisible();
    await expect(thumbnail).toHaveCSS('clip-path', /^polygon\(/);
    await expect(meta.getByText(/^Preparing/)).toBeHidden();
    await expect(item.getByRole('button', {name: 'Remove launch-notes.txt'})).toHaveCount(0);
    await expect(item.getByRole('progressbar')).toBeHidden();
    await expect(composer(page).locator('.acorn-composer-status')).toBeHidden();
    await page.screenshot({path: info.outputPath('attachment-preparing.png')});
    await expectInCorner(indicator);
    const spinning = (await indicator.boundingBox())!;
    releaseUpload();
    const inspect = item.getByRole('button', {name: 'Inspect launch-notes.txt'});
    const remove = item.getByRole('button', {name: 'Remove launch-notes.txt'});
    await expect(inspect).toBeEnabled();
    await expect(inspect.locator('[data-acorn-attachment-picker-icon]')).toBeHidden();
    await expect(remove).toBeVisible();
    await expectInCorner(remove);
    const removable = (await remove.boundingBox())!;
    expect(spinning.x + spinning.width / 2).toBeCloseTo(removable.x + removable.width / 2, 0);
    expect(spinning.y + spinning.height / 2).toBeCloseTo(removable.y + removable.height / 2, 0);
    await expect(indicator).toBeHidden();
  } finally {
    releaseMention();
    releaseUpload();
    await close();
  }
});

test('opening a report shows a document skeleton in its companion panel', async ({context, page}, info) => {
  const wire = sdkChatApi();
  const answer = wire.messages.get(savedChatId)![1]!;
  answer.content = 'The checklist is ready. <artifact-marker type="report" id="launch-report" stream_status="completed" />';
  wire.artifacts.set('launch-report', {
    id: 'launch-report', conversation_id: savedChatId, artifact_type: 'report',
    content: { title: 'Launch checklist', content: 'Confirm both approvals.' }, state: {},
  });
  const release = hold(wire, url => url.pathname.endsWith('/api/v1/artifacts/launch-report'));
  const {close} = await connectLiveChat(context, page, wire);
  try {
    await page.getByRole('button', {name: 'Open Report', exact: true}).click();
    const loading = page.locator('acorn-panel:visible').getByRole('status', { name: 'Loading artifact', exact: true });
    await expect(loading.locator('acorn-skeleton').first()).toBeVisible();
    await expect(loading.locator(spinner)).toHaveCount(0);
    await page.screenshot({path: info.outputPath('artifact-preview-loading.png')});
    release();
    await expect(page.getByText('Confirm both approvals.', {exact: true})).toBeVisible();
    await expect(loading).toHaveCount(0);
  } finally {
    release();
    await close();
  }
});

test('a report that fails to load keeps retry inside its companion alert', async ({context, page}) => {
  const wire = sdkChatApi();
  const answer = wire.messages.get(savedChatId)![1]!;
  answer.content = 'The checklist is ready. <artifact-marker type="report" id="launch-report" title="Launch checklist" />';
  wire.artifacts.set('launch-report', {
    id: 'launch-report', conversation_id: savedChatId, artifact_type: 'report',
    content: { title: 'Launch checklist', content: 'Confirm both approvals.' }, state: {},
  });
  const fetcher = wire.fetcher;
  let failures = 1;
  let status = 503;
  let release!: () => void;
  const retryResponse = new Promise<void>(resolve => { release = resolve; });
  wire.fetcher = (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    if (url.pathname.endsWith('/api/v1/artifacts/launch-report') && failures > 0) {
      failures--;
      const response = Response.json({ detail: 'Internal diagnostic' }, { status });
      return status === 410 ? retryResponse.then(() => response) : Promise.resolve(response);
    }
    return fetcher(input, init);
  };
  const {close} = await connectLiveChat(context, page, wire);
  try {
    const open = page.getByRole('button', {name: 'Open Launch checklist', exact: true});
    const panel = page.getByRole('button', {name: 'Close artifact', exact: true});
    const error = page.locator('acorn-inline-alert').filter({ has: page.getByRole('alert').filter({ hasText: 'Couldn’t load this report.' }) });
    await open.press('Enter');
    await expect(page.getByText('Confirm both approvals.', {exact: true})).toBeVisible();
    await expect(error).toBeHidden();
    await panel.press('Enter');

    failures = Infinity;
    await open.press('Enter');
    await expect(error).toBeVisible();
    failures = 0;
    await error.getByRole('button', {name: 'Try again', exact: true}).press('Enter');
    await expect(page.getByText('Confirm both approvals.', {exact: true})).toBeVisible();
    await expect(error).toBeHidden();
    await expect(page.getByRole('heading', {name: 'Launch checklist', exact: true, level: 3})).toBeFocused();
    await panel.press('Enter');

    failures = Infinity;
    await open.press('Enter');
    await expect(error).toBeVisible();
    status = 410;
    const retry = error.getByRole('button', {name: 'Try again', exact: true});
    await retry.press('Enter');
    await expect(retry).toHaveAttribute('aria-busy', 'true');
    await expect(retry).toBeDisabled();
    await expect(page.getByRole('heading', {name: 'Launch checklist', exact: true, level: 3})).toBeFocused();
    release();
    await expect(page.getByRole('alert').filter({hasText: 'This report is no longer available.'})).toBeVisible();
    await expect(page.getByRole('button', {name: 'Try again', exact: true})).toHaveCount(0);
    await expect(page.getByText('Internal diagnostic')).toHaveCount(0);
    await panel.press('Enter');
    await expect(open).toBeDisabled();
  } finally {
    release();
    await close();
  }
});

for (const [type, title, content, expected] of [
  ['meetings', 'Meetings', { meetings: [{ name: 'Design review', start: '2027-01-12T09:00:00Z' }] }, 'Design review'],
  ['action_list', 'Recommendations', { rows: [{ action: 'Schedule a review', reason: 'The pilot ends on Friday' }] }, 'Schedule a review'],
  ['table', 'Sales by region', { dataset: {
    columns: [{ name: 'Region' }, { name: 'Orders' }], rows: [{ Region: 'North', Orders: 42 }], total_rows: 1, truncated: false,
  } }, 'North'],
  ['data_dictionary', 'Sales glossary', { summary: 'Sales model', rows: [
    { name: 'Revenue', kind: 'Measure', definition: 'Sum of order values' },
  ] }, 'Sum of order values'],
  ['spreadsheet', 'Renewal workbook', {
    sheets: [{ name: 'Forecast', cells: { A1: { formula: '=6*7' } } }],
    calculation: { sheets: [{ name: 'Forecast', row_count: 3, column_count: 2, cells: { A1: { display: '42', value: 42 } } }] },
  }, '42'],
  ['kpi_card', 'Accounts', { kpis: [{ title: 'Active accounts', value: 42 }] }, 'Active accounts'],
  ['draft_email', 'Renewal', { to: ['ava@example.com'], subject: 'Renewal', body: 'Please review the proposal.' }, 'Please review the proposal.'],
] as const) {
  test('artifact placeholder yields to saved ' + type, async ({context, page}) => {
    const wire = sdkChatApi();
    const id = 'art_loading';
    const panel = type === 'draft_email' || type === 'spreadsheet';
    wire.artifactTypes.set(type, panel ? 'panel' : 'inline');
    wire.artifacts.set(id, {
      id, conversation_id: savedChatId, artifact_type: type, content, preview: {title},
      updated_at: '2026-12-24T12:00:00Z', state: {stream_status: 'complete'},
    });
    wire.messages.get(savedChatId)![1]!.content = `<artifact-marker id="${id}" type="${type}" title="${title}" stream_status="complete" />`;
    const release = hold(wire, url => url.pathname.endsWith('/api/v1/artifacts/' + id));
    const {close} = await connectLiveChat(context, page, wire);
    try {
      if (panel) await page.getByRole('button', {name: 'Open ' + title, exact: true}).click();
      const view = page.locator(panel ? 'acorn-panel[data-acorn-chat-artifact]:visible' : '[data-acorn-chat-inline-media]:visible');
      const status = view.getByRole('status', {name: 'Loading artifact', exact: true});
      await expect(status.locator('acorn-skeleton').first()).toBeVisible();
      await expect(view.locator('acorn-empty-state:visible,acorn-loading-indicator:visible')).toHaveCount(0);
      release();
      await expect(view.getByText(expected, {exact: false}).filter({ visible: true }).first()).toBeVisible();
      await expect(status).toHaveCount(0);
    } finally {
      release();
      await close();
    }
  });
}
