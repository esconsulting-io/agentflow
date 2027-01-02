import { createUiReviewCapture, createUiReviewProbes } from '../../vendor/bugspray-ui-review/probes/bugspray-probes.mjs';
import { expect, test, type Page } from '@playwright/test';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat } from './chat-live-fixture';

const html = '<!doctype html><html><body><h1>Retention review</h1></body></html>';
const turn = { round: 1, speaker: 'Risk reviewer', model: 'Review model', argument: 'Keep the conservative estimate.' };
const executions = [
  { type: 'code_execution_result', title: 'JavaScript execution', content: {
    language: 'javascript', status: 'success', code: 'result = 6 * 7', stdout: 'Processed orders', result: 42,
    execution_time: 0.24, error: null, stdout_truncated: false, dataset: { rows: 2, truncated: false },
  } },
  { type: 'code_execution_result', title: 'Python execution', content: {
    language: 'python', status: 'error', code: 'result = 1 / 0', stdout: '', result: null,
    execution_time: 1.2, error: 'ZeroDivisionError', stdout_truncated: false, dataset: null,
  } },
];
const artifacts = [
  { type: 'python_execution_result', title: 'Python analysis', content: {
    status: 'success', code: 'print(42)', stdout: '42', result: { count: 42 }, execution_time: 0.24,
  } },
  { type: 'draft_plan', title: 'Retention plan', content: {
    version: 1, steps: [{ id: 'step_1', content: 'Review renewal dates', status: 'in_progress' }],
  } },
  { type: 'draft_task', title: 'Follow-up task', content: {
    name: 'Send the renewal summary', description: 'Include dates and owners.', dueAt: '2026-12-02T15:00:00Z',
    assignees: [{ userId: 'nora', name: 'Nora Kim' }],
  } },
  { type: 'draft_linear_issue', title: 'Linear draft', content: {
    title: 'Add renewal filters', description: 'Filter by due date.', team: { id: 'growth', name: 'Growth' }, priority: 'high',
  } },
  { type: 'tasks_table', title: 'Follow-up tasks', content: {
    tasks: [{ uuid: 'task-one', name: 'Confirm the renewal date', priority: 'high' }],
  } },
  { type: 'tasks_table', title: 'Linked tasks', content: { taskUuids: ['linked-task'] } },
  { type: 'automation', title: 'Weekly digest', content: {
    automationUuid: '31fe4f8a-d6b4-44ad-8d08-49360fca9395', triggerKind: 'SCHEDULE',
    name: 'Weekly digest', status: 'ACTIVE', triggerText: 'Every Monday', steps: [{ label: 'Prepare the renewal digest' }],
  } },
  { type: 'model_council', title: 'Council review', content: {
    question: 'Which estimate should we use?', orchestration_mode: 'round_robin', phase: 'complete',
    turns: [turn], synthesis: 'Use the lower estimate.', judgment_type: ['consolidated_recommendation'],
  } },
  { type: 'model_election', title: 'Estimate ballot', content: {
    question: 'Which estimate should we use?', phase: 'complete', ballot_type: 'single_choice', turns: [turn],
    votes: [{ speaker: turn.speaker, model: turn.model, vote: 'Conservative' }],
    tally: { options: [{ option: 'Conservative', votes: 1 }], winners: ['Conservative'] },
  } },
  { type: 'magazine', displayMode: 'inline' as const, title: 'Renewal magazine', content: { html } },
  { type: 'html_canvas', displayMode: 'inline' as const, title: 'Renewal canvas', content: { html } },
  { type: 'motion_html_canvas', displayMode: 'inline' as const, title: 'Motion summary', content: { html, aspect_ratio: '9:16', duration_seconds: 3 } },
  { type: 'podcast_episode', displayMode: 'inline' as const, title: 'Renewal podcast', content: {
    script: [{ speaker_name: 'Nora', text: 'Here is the renewal outlook.' }],
    hosts: ['Nora'], audio_file_id: 'renewal-audio', audio_filename: 'renewal.wav', duration_seconds: 1,
  } },
];

function fixture(selected: (typeof artifacts | typeof executions)[number][] = artifacts) {
  const wire = sdkChatApi();
  const markers = selected.map((item, index) => {
    const { title, type, content } = item;
    const displayMode = "displayMode" in item ? item.displayMode : undefined;
    wire.artifactTypes.set(type, displayMode ?? 'panel');
    const id = 'saved-artifact-' + index;
    wire.artifacts.set(id, {
      id, conversation_id: savedChatId, artifact_type: type, content: { title, ...content }, state: {},
    });
    return `<artifact-marker type="${type}" id="${id}" title="${title}" stream_status="completed" />`;
  });
  wire.messages.set(savedChatId, [
    { id: 'request', role: 'user', content: 'Review the upcoming renewals.' },
    { id: 'reply', role: 'assistant', content: 'Here is the renewal review.\n' + markers.join('\n') },
  ]);
  return wire;
}

function opener(page: Page, title: string) {
  return page.getByRole('button', { name: 'Open ' + title, exact: true });
}

function companion(page: Page) {
  return page.locator('acorn-panel').filter({
    has: page.getByRole('button', { name: 'Close artifact', exact: true }),
  }).filter({ visible: true }).last();
}

test('a later reference opens the ready artifact after an earlier failed occurrence', async ({ context, page }) => {
  const wire = sdkChatApi();
  const id = 'art_renewal_forecast';
  const title = 'Renewal forecast';
  const marker = (state: string) => `<artifact-marker type="report" id="${id}" title="${title}" stream_status="${state}" />`;
  wire.messages.get(savedChatId)!.push(
    { id: 'failed-forecast', role: 'assistant', content: 'The first attempt failed. ' + marker('error') },
    { id: 'retry-forecast', role: 'user', content: 'Try the forecast again.' },
    { id: 'ready-forecast', role: 'assistant', content: 'Here is the updated forecast. ' + marker('complete') },
  );
  wire.artifacts.set(id, { id, conversation_id: savedChatId, artifact_type: 'report',
    content: { title, content: 'Renewals are on track for the pilot.' } });
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const cards = opener(page, title);
    await expect(cards).toHaveCount(2);
    await expect(cards.first()).toBeDisabled();
    const ready = cards.last();
    await ready.focus();
    await page.keyboard.press('Shift+Tab');
    await page.keyboard.press('Tab');
    await expect(ready).toBeFocused();
    await expect(ready).toHaveCSS('outline-style', 'none');
    await ready.press('Enter');
    await expect(companion(page).getByText('Renewals are on track for the pilot.', { exact: true })).toBeVisible();
  } finally {
    await close();
  }
});

test('artifact rows open the canvas and a wide result can expand and collapse', async ({ context, page }, info) => {
  await page.setViewportSize({ width: 1600, height: 900 });
  const wire = fixture(artifacts.slice(0, 2));
  const reply = wire.messages.get(savedChatId)![1]!;
  reply.content += '\n<artifact-marker type="report" id="renewal-report" title="Renewal report" stream_status="failed" />';
  reply.content += '\n<artifact-marker type="report" id="stopped-forecast" title="Stopped forecast" stream_status="cancelled" />';
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const unavailable = page.locator('acorn-artifact-result-item').filter({ has: opener(page, 'Renewal report') });
    await expect(unavailable.locator('[data-acorn-timeline-region=artifact-status]')).toHaveText('Failed');
    await expect(opener(page, 'Renewal report')).toBeDisabled();
    const stopped = opener(page, 'Stopped forecast');
    await expect(stopped).toBeDisabled();
    for (const title of [opener(page, 'Renewal report'), stopped]) {
      await expect(title).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
      await expect(title).toHaveCSS('border-top-color', 'rgba(0, 0, 0, 0)');
    }
    await expect(page.locator('acorn-artifact-result-item').filter({ has: stopped }).locator('[data-acorn-timeline-region=artifact-status]')).toHaveText('Cancelled');
    const open = opener(page, 'Python analysis');
    const row = page.getByRole('group', { name: 'Python analysis', exact: true }).filter({ has: open }).last();
    await expect(open).toHaveAttribute('aria-pressed', 'false');
    await expect(row).toHaveCSS('width', '600px');
    await expect(row).toHaveCSS('padding', '8px 16px');
    await page.mouse.move(0, 0);
    const restingFill = await row.evaluate(card => getComputedStyle(card).backgroundColor);
    await open.focus();
    await page.keyboard.press('Shift+Tab');
    await page.keyboard.press('Tab');
    await expect(open).toBeFocused();
    await expect(open).toHaveCSS('outline-style', 'none');
    await expect(row).toHaveCSS('outline-style', 'none');
    await expect(row).not.toHaveCSS('background-color', restingFill);
    await open.hover();
    const hoverFill = await row.evaluate(card => getComputedStyle(card).backgroundColor);
    await page.mouse.down();
    await expect(row).not.toHaveCSS('background-color', hoverFill);
    await expect(open).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
    await page.mouse.up();
    const panel = companion(page);
    const panelHeading = panel.getByRole('heading', { name: 'Python analysis', exact: true, level: 3 });
    await expect(panelHeading).toBeFocused();
    await expect(open).toHaveAttribute('aria-pressed', 'true');
    await page.mouse.move(0, 0);
    await expect(row).not.toHaveCSS('background-color', restingFill);
    const other = page.getByRole('group', { name: 'Retention plan', exact: true })
      .filter({ has: opener(page, 'Retention plan') }).last();
    await expect(other).toHaveCSS('background-color', restingFill);
    await panel.getByRole('button', { name: 'Close artifact', exact: true }).click();
    await row.click({ position: { x: 4, y: 4 } });
    await expect(panelHeading).toBeFocused();
    await expect(page.getByRole('textbox', { name: 'Message', exact: true })).toBeVisible();
    const firstRow = (await row.boundingBox())!;
    const nextRow = (await page.getByRole('group', { name: 'Retention plan', exact: true })
      .filter({ has: opener(page, 'Retention plan') }).last().boundingBox())!;
    expect(nextRow.y - (firstRow.y + firstRow.height)).toBeLessThanOrEqual(16);
    const split = panel.locator('..');
    const arrangement = split.locator('.arrangement').first();
    await expect.poll(() => arrangement.evaluate(node => node.getAnimations().length)).toBe(0);
    const defaultWidth = (await panel.boundingBox())!.width;
    expect(defaultWidth).toBeLessThanOrEqual(641);
    await expect(split.locator(':scope > [slot="primary"] acorn-conversation-inbox')).toBeVisible();
    await expect.poll(async () => (await panel.boundingBox())?.y).toBe((await split.boundingBox())?.y);
    await page.screenshot({ path: info.outputPath('chat-artifact-split.png') });

    const stableWidth = async () => {
      const width = (await panel.boundingBox())!.width;
      await arrangement.evaluate(node => Promise.all(node.getAnimations().map(animation => animation.finished)));
      expect((await panel.boundingBox())!.width).toBeCloseTo(width, 0);
      return width;
    };
    await panel.getByRole('button', { name: 'Expand artifact panel', exact: true }).press('Enter');
    expect(await stableWidth()).toBeGreaterThan(defaultWidth + 100);
    await panel.getByRole('button', { name: 'Collapse artifact panel', exact: true }).press('Enter');
    expect(await stableWidth()).toBeCloseTo(defaultWidth, 0);

    await page.setViewportSize({ width: 681, height: 900 });
    await expect.poll(async () => Math.round((await split.boundingBox())!.width)).toBe(681);
    await expect(split).toHaveAttribute('view', 'split');
    await expect(panel.getByRole('button', { name: 'Expand artifact panel', exact: true })).toBeHidden();

    await page.setViewportSize({ width: 390, height: 844 });
    await expect(panel.getByRole('button', { name: 'Expand artifact panel', exact: true })).toBeHidden();
    await expect(page.getByRole('textbox', { name: 'Message', exact: true })).toBeHidden();
    await page.getByRole('link', { name: 'Skip to content' }).press('Enter');
    await expect(panelHeading).toBeFocused();
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    await page.screenshot({ path: info.outputPath('chat-artifact-narrow.png') });
    await panel.getByRole('button', { name: 'Close artifact', exact: true }).press('Enter');
    await expect(open).toBeFocused();
    await expect(open).toHaveAttribute('aria-pressed', 'false');
    await expect(open).toHaveCSS('outline-style', 'none');
    expect((await row.boundingBox())!.width).toBeLessThanOrEqual(390);
    await page.emulateMedia({ forcedColors: 'active' });
    await expect(open).toHaveCSS('outline-style', 'solid');
    const forcedBackground = await open.evaluate(element => getComputedStyle(element).backgroundColor);
    await expect(open).toHaveCSS('border-top-color', forcedBackground);
  } finally {
    await close();
  }
});

test('saved media previews render inline and other saved artifacts open native panel bodies', async ({ context, page }, testInfo) => {
  const wire = fixture();
  const original = wire.fetcher;
  let audioReads = 0;
  wire.fetcher = async (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    if (url.pathname.endsWith('/attachments/renewal-audio/download') && url.searchParams.get('artifact_id') === 'saved-artifact-12') {
      if (++audioReads === 1) return Response.json({ detail: 'Audio temporarily unavailable' }, { status: 503 });
      const wav = Buffer.alloc(16044);
      wav.write('RIFF', 0); wav.writeUInt32LE(wav.length - 8, 4); wav.write('WAVEfmt ', 8);
      wav.writeUInt32LE(16, 16); wav.writeUInt16LE(1, 20); wav.writeUInt16LE(1, 22);
      wav.writeUInt32LE(8000, 24); wav.writeUInt32LE(16000, 28);
      wav.writeUInt16LE(2, 32); wav.writeUInt16LE(16, 34); wav.write('data', 36);
      wav.writeUInt32LE(wav.length - 44, 40);
      return new Response(wav, { headers: { 'Content-Type': 'audio/wav' } });
    }
    if (url.pathname.endsWith('/podcast-episode/voices')) {
      return Response.json({ voices: [{ id: 'ara', label: 'Ara', description: 'Warm' }, { id: 'rex', label: 'Rex', description: 'Clear' }] });
    }
    return original(input, init);
  };
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  const { close } = await connectLiveChat(context, page, wire);
  try {
    for (const [title, text] of [
      ['Python analysis', '42'],
      ['Retention plan', 'Review renewal dates'],
      ['Follow-up task', 'Send the renewal summary'],
      ['Linear draft', 'Add renewal filters'],
      ['Follow-up tasks', 'Confirm the renewal date'],
      ['Linked tasks', 'Linked task details require a task service provided by the host.'],
      ['Weekly digest', 'Prepare the renewal digest'],
      ['Council review', 'Use the lower estimate.'],
      ['Estimate ballot', 'Winner: Conservative'],
    ] as [string, string | RegExp][]) {
      await opener(page, title!).click();
      const body = companion(page);
      await expect(body.getByText(text, { exact: true }).filter({ visible: true }).first()).toBeVisible();
      if (title === 'Follow-up task') await expect(body.getByRole('button', { name: 'Create task', exact: true })).toBeDisabled();
      if (title === 'Linear draft') await expect(body.getByRole('button', { name: 'Create issue', exact: true })).toBeHidden();
      await page.getByRole('button', { name: 'Close artifact', exact: true }).click();
      await expect(opener(page, title!)).toBeFocused();
    }
    const transcript = page.getByRole('list', { name: 'Conversation messages', exact: true });
    const revealPreview = (title: string) => transcript.locator('[data-acorn-chat-inline-media]')
      .filter({ has: page.getByText(title, { exact: true }) })
      .scrollIntoViewIfNeeded();
    for (const [title, type] of [['Renewal magazine', 'magazine'], ['Renewal canvas', 'html_canvas'], ['Motion summary', 'motion_html_canvas']]) {
      await revealPreview(title!);
      const preview = transcript.locator(`article[data-media-kind="${type}"]`);
      await expect(preview.locator('iframe').first()).toBeVisible();
      if (type === 'html_canvas') {
        await page.screenshot({ path: testInfo.outputPath('native-canvas-inline.png') });
        const expand = preview.getByRole('button', { name: 'Expand HTML canvas', exact: true });
        await expand.press('Space');
        const closeCanvas = page.getByRole('button', { name: 'Close HTML canvas', exact: true });
        await expect(closeCanvas).toBeVisible();
        await closeCanvas.press('Escape');
        await expect(expand).toBeFocused();
      }
    }
    await revealPreview('Renewal podcast');
    const podcast = transcript.locator('[data-acorn-chat-inline-media]').filter({ has: page.locator('article[data-media-kind="podcast_episode"]') });
    await expect(podcast.locator('audio')).toHaveAttribute('src', /^blob:/);
    await expect(podcast.getByRole('button', { name: 'Download MP3', exact: true })).toBeEnabled();
    expect(audioReads).toBe(2);
    await page.setViewportSize({ width: 390, height: 844 });
    await podcast.scrollIntoViewIfNeeded();
    await expect(podcast).toBeInViewport();
    await expect(companion(page)).toBeHidden();
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    await page.screenshot({ path: testInfo.outputPath('native-podcast-narrow.png') });
    expect(errors).toEqual([]);
    expect(wire.calls.some(call => call.path === '/api/v1/artifacts/types')).toBe(false);
  } finally {
    await close();
  }
});

test('an inline preview retries its own read and retires on conversation switch', async ({ context, page }) => {
  const wire = fixture(artifacts.filter(artifact => artifact.type === 'html_canvas'));
  const fetcher = wire.fetcher;
  let blocked = true;
  wire.fetcher = (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    if (blocked && url.pathname.endsWith('/artifacts/saved-artifact-0')) {
      return Promise.resolve(Response.json({ detail: 'Preview temporarily unavailable' }, { status: 503 }));
    }
    return fetcher(input, init);
  };
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const transcript = page.getByRole('list', { name: 'Conversation messages', exact: true });
    const previewCard = transcript.locator('[data-acorn-chat-inline-media]');
    const error = transcript.getByRole('alert').filter({ hasText: 'Couldn’t load this html canvas.' });
    await previewCard.scrollIntoViewIfNeeded();
    await expect(error).toBeVisible();
    blocked = false;
    await transcript.getByRole('button', { name: 'Try again', exact: true }).press('Enter');
    const preview = transcript.locator('article[data-media-kind="html_canvas"]');
    await expect(preview.locator('iframe').first()).toBeVisible();
    await expect(error).toBeHidden();
    await expect(companion(page)).toBeHidden();

    await page.getByRole('button', { name: 'New conversation', exact: true }).first().click();
    await expect(preview).toBeHidden();
    wire.artifacts.get('saved-artifact-0')!.content = { title: 'Renewal canvas', html: '<h1>Updated renewal review</h1>' };
    await page.getByRole('list', { name: 'Conversations', exact: true }).getByRole('button', { name: 'Saved conversation', exact: true }).click();
    await previewCard.scrollIntoViewIfNeeded();
    const frame = preview.locator('iframe').first();
    await expect(frame).toBeVisible();
    await expect(frame).toHaveAttribute('srcdoc', /Updated renewal review/);
  } finally {
    await close();
  }
});

test('plan editing sends a scoped step operation and reopening shows the saved plan', async ({ context, page }) => {
  const wire = fixture(artifacts.filter(artifact => artifact.type === 'draft_plan'));
  wire.messages.get(savedChatId)![1]!.artifact_refs = [{
    artifact_id: 'saved-artifact-0', artifact_type: 'draft_plan', title: 'Retention plan',
    display_config: { plan_progress: { completed: 0, total: 1 } },
  }];
  const original = wire.fetcher;
  const writes: unknown[] = [];
  wire.fetcher = async (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    if (init?.method === 'PATCH' && url.pathname.endsWith('/artifacts/saved-artifact-0/content')) {
      const value = wire.artifacts.get('saved-artifact-0')!;
      const prior = value.content as { version: number; steps: Record<string, unknown>[] };
      const body = JSON.parse(String(init.body));
      writes.push(body);
      value.content = {
        ...prior, version: prior.version + 1,
        steps: [...prior.steps, { id: 'step_2', content: body.ops[0].stepContent, status: 'pending' }],
      };
      return Response.json({ ...value, content_hash: 'b'.repeat(64) });
    }
    return original(input, init);
  };
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const open = opener(page, 'Retention plan');
    const slat = page.locator('acorn-artifact-result-item').filter({ has: open });
    await expect(slat).toContainText('0 of 1 complete');
    await open.click();
    await companion(page).getByRole('button', { name: 'Add step', exact: true }).click();
    const step = companion(page).getByRole('textbox', { name: 'New plan step' });
    await step.fill('Check the renewal owner');
    await step.press('Enter');
    await expect(companion(page).getByText('Check the renewal owner', { exact: true })).toBeVisible();
    await expect.poll(() => writes).toEqual([{ ops: [{ operation: 'add_step', stepContent: 'Check the renewal owner' }] }]);
    await expect(slat).toContainText('0 of 2 complete');
    await page.getByRole('button', { name: 'Close artifact', exact: true }).click();
    await open.click();
    await expect(companion(page).getByText('Check the renewal owner', { exact: true })).toBeVisible();
  } finally {
    await close();
  }
});

test('runtime tables keep both columns on mobile and omit private tool source', async ({ context, page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  const wire = sdkChatApi();
  const id = 'art_aabbcc112233';
  const title = 'TypeScript result';
  wire.artifactTypes.set('runtime_result', 'inline');
  wire.artifacts.set(id, {
    id, conversation_id: savedChatId, artifact_type: 'runtime_result', state: {},
    content: { language: 'typescript', status: 'success', execution_time: 0.012,
      result: [{ orders: 13, region: 'North' }, { orders: 0, region: 'South' }] },
  });
  wire.messages.set(savedChatId, [{ id: 'reply', role: 'assistant',
    content: `<artifact-marker type="runtime_result" id="${id}" title="${title}" stream_status="completed" />` }]);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const reader = page.locator('acorn-python-execution-reader');
    await expect(reader.getByRole('columnheader')).toHaveCount(2);
    await expect(reader.getByRole('row').last()).toContainText('South');
    await expect(reader.getByRole('row').last()).toContainText('0');
    await expect(reader.getByRole('tab')).toHaveCount(0);
    await expect(reader.getByText('Show all columns')).toHaveCount(0);
  } finally { await close(); }
});

test('a narrow warehouse result keeps measures visible and sorts them numerically', async ({ context, page }) => {
  await page.setViewportSize({ width: 375, height: 800 });
  const wire = sdkChatApi();
  const id = 'art_daily_orders';
  const type = 'warehouse_query_result';
  const title = 'Daily orders';
  wire.artifactTypes.set(type, 'panel');
  wire.artifacts.set(id, {
    id, artifact_type: type, conversation_id: savedChatId, preview: { title }, state: { stream_status: 'complete' },
    content: {
      fields: ['Date', 'Orders', 'Returns'],
      columns: [{ name: 'Date', type_family: 'temporal' }, { name: 'Orders', type_family: 'numeric' },
        { name: 'Returns', type_family: 'numeric' }],
      records: [{ Date: '2026-01-01', Orders: 10, Returns: 1 }, { Date: '2026-01-02', Orders: 2, Returns: 0 }],
      sql_executed: 'SELECT Date, Orders, Returns FROM daily_orders',
    },
  });
  wire.messages.get(savedChatId)!.push({ id: 'daily', role: 'assistant',
    content: `<artifact-marker id="${id}" type="${type}" title="${title}" stream_status="complete" />` });
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await opener(page, title).click();
    const panel = companion(page);
    await expect(panel.getByRole('heading', { name: title })).toHaveCount(1);
    await expect(panel.getByRole('columnheader')).toHaveCount(3, {timeout: 15000});
    await panel.getByRole('button', { name: 'Sort Orders' }).click();
    await expect(panel.getByRole('row').nth(1)).toContainText('2026-01-02');
    const sql = panel.locator('acorn-button[slot="actions"]').getByRole('button', { name: 'View SQL' });
    await sql.press('Enter');
    await expect(panel.getByRole('button', { name: 'Hide SQL' })).toHaveAttribute('aria-expanded', 'true');
    const viewer = panel.locator('acorn-code-viewer:visible');
    await expect(viewer.getByText('SQL', { exact: true })).toBeVisible();
    await viewer.hover();
    await viewer.getByRole('button', { name: 'Copy code' }).click({ trial: true });
  } finally {
    await close();
  }
});

test('standalone automation previews use only the saved artifact', async ({ context, page }) => {
  const wire = fixture(artifacts.filter(item => item.type === 'automation'));
  const requests: string[] = [];
  page.on('request', request => {
    const path = new URL(request.url()).pathname;
    if (/\/(?:agent-automations|automations|goal\/waits)(?:\/|$)/.test(path)) requests.push(path);
  });
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await opener(page, 'Weekly digest').click();
    const panel = companion(page);
    await expect(panel.getByText('Prepare the renewal digest', { exact: true }).first()).toBeVisible();
    await expect(panel.getByRole('button', { name: /pause|cancel|resume/i })).toHaveCount(0);
    await panel.getByRole('button', { name: 'Close artifact' }).click();
    expect(requests).toEqual([]);
  } finally { await close(); }
});

for (const width of [390, 1280]) {
  test('code execution results show output, failure and source at ' + width, async ({ context, page }, info) => {
    await page.setViewportSize({ width, height: 844 });
    const { close } = await connectLiveChat(context, page, fixture(executions));
    try {
      for (const { title, content } of executions) {
        await opener(page, title).click();
        const panel = companion(page);
        await expect(panel.getByText(content.error ?? content.stdout, { exact: true }).first()).toBeVisible();
        const probes = createUiReviewProbes(createUiReviewCapture(page, page.url(), title), 200);
        await probes.run('tab-content-gap', { tabs: panel.getByRole('tablist'), content: panel.locator('acorn-text p').first() });
        await probes.run('no-horizontal-overflow', { workspace: page.locator('html'), width });
        if (!content.error) await expect(panel.getByText('42', { exact: true }).first()).toBeVisible();
        await page.screenshot({ path: info.outputPath(content.language + '-output.png') });
        await panel.getByRole('tab', { name: title.split(' ')[0], exact: true }).click();
        await expect(panel.locator('acorn-code-viewer[language="' + content.language + '"]')).toContainText(content.code);
        await page.screenshot({ path: info.outputPath(content.language + '-source.png') });
        await page.getByRole('button', { name: 'Close artifact', exact: true }).click();
      }
    } finally { await close(); }
  });
}
