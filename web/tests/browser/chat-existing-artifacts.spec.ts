import { execFileSync } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import { expect, test, type Locator, type Page } from '@playwright/test';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat, waitForChatComposer } from './chat-live-fixture';

const downloadTest = test.extend({ acceptDownloads: true });

const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jB9sAAAAASUVORK5CYII=', 'base64');
const renewalWorkbook = {
  sheets: [
    { name: 'Forecast', cells: { A1: { value: 'Projected renewals' }, B1: { formula: '=6*7' } } },
    { name: 'Inputs', cells: { A1: { value: 'Current contracts' }, B1: { value: 6 }, A2: { value: 'Renewal periods' }, B2: { value: 7 } } },
  ],
  calculation: { sheets: [
    { name: 'Forecast', row_count: 1, column_count: 2, cells: { A1: { display: 'Projected renewals', value: 'Projected renewals' }, B1: { display: '42', value: 42 } } },
    { name: 'Inputs', row_count: 2, column_count: 2, cells: {
      A1: { display: 'Current contracts', value: 'Current contracts' }, B1: { display: '6', value: 6 },
      A2: { display: 'Renewal periods', value: 'Renewal periods' }, B2: { display: '7', value: 7 },
    } },
  ] },
};
const artifacts = {
  html_canvas: { title: 'Renewal canvas', content: { html: '' } },
  chart: { title: 'Renewal chart', content: { kind: 'bar', label_key: 'month', dataset: { total_rows: 2, truncated: false, columns: [{ name: 'month' }, { name: 'count' }], rows: [{ month: 'January', count: 5 }, { month: 'February', count: 7 }] }, series: [{key:'count', label:'Renewals'}] } },
  sparkline: { title: 'Renewal trend', content: { values: [5, 7, 8] } },
  timeline: { title: 'Renewal timeline', content: { items: [{ title: 'Send the renewal notice', status: 'current', date: '2026-11-23' }] } },
  quiz: { title: 'Renewal quiz', content: { questions: [{ question: 'Who owns the renewal?', options: ['Account owner', 'Recruiter'], correct: 0, explanation: 'The owner reviews the agreement.' }] } },
  kpi_card: { title: 'Renewal metrics', content: { kpis: [{ title: 'Active accounts', value: 42, change: 3, trend: 'up' }, { title: 'Revenue', unit: '$', value: 184250, target: 200000 }] } },
  word_cloud: { title: 'Renewal themes', content: { words: [{ text: 'Expansion', weight: 9 }, { text: 'Retention', weight: 6 }] } },
  youtube_video: { title: 'Renewal walkthrough', content: { videoId: 'dQw4w9WgXcQ', channel: 'Renewal team' } },
  generated_image: { title: 'Renewal illustration', content: { image_file_id: 'illustration-png', filename: 'renewal.png', width: 1, height: 1 } },
  meetings: { title: 'Renewal meetings', content: { meetings: [{ name: 'Contract review', startDateTime: '2026-11-23T15:00:00Z', endDateTime: '2026-11-23T15:30:00Z', timezone: 'America/New_York' }] } },
  saved_file: { title: 'Renewal notes', content: { file_id: 'notes-txt', name: 'renewal.txt', content_type: 'text/plain' } },
  spreadsheet: { title: 'Renewal workbook', content: {
    sheets: [{ name: 'Forecast', cells: { A1: { formula: '=6*7' } } }],
    calculation: { sheets: [{ name: 'Forecast', row_count: 3, column_count: 2, cells: { A1: { display: '42', value: 42 } } }] },
  } },
  draft_skill: { title: 'Renewal skill draft', content: { name: 'renewal-review', description: 'Review contract dates.', body: '# Renewal steps\n\nCheck the approval period.', files: { 'templates/review.md': '## Approval\n\nVerify **dates**.' } } },
  draft_tool: { title: 'Renewal tool draft', content: { name: 'renewal_status', description: 'Return the current renewal status.', function_code: 'export function renewal_status() { return "current"; }', approval_required: true, args_schema: { type: 'object', properties: { account: { type: 'string' } }, required: ['account'] } } },
  draft_artifact_renderer: { title: 'Renewal renderer draft', content: { mdx: { catalog_id: 'basic', source: '@surface renewal catalog=basic\n@root\n<Text id="preview">Renewal renderer preview</Text>' }, example_data: {} } },
  report: { title: 'Renewal report', content: { content: '# Contract outlook\n\nAnnual renewals are on track.' } },
};

function samplePdf() {
  const drawing = '0 0 1 rg\n20 20 100 100 re f\n';
  const objects = [
    '<< /Type /Catalog /Pages 2 0 R >>',
    '<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R >>',
    '<< /Length ' + drawing.length + ' >>\nstream\n' + drawing + 'endstream',
  ];
  let body = '%PDF-1.4\n';
  const offsets = objects.map((object, index) => {
    const offset = body.length;
    body += (index + 1) + ' 0 obj\n' + object + '\nendobj\n';
    return String(offset).padStart(10, '0') + ' 00000 n \n';
  });
  const start = body.length;
  return body + 'xref\n0 5\n0000000000 65535 f \n' + offsets.join('') +
    'trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n' + start + '\n%%EOF\n';
}

function fixture(types: readonly (keyof typeof artifacts)[]) {
  const wire = sdkChatApi();
  const markers = types.map(type => {
    const { title, content } = artifacts[type];
    const id = 'saved-' + type;
    wire.artifacts.set(id, { id, conversation_id: savedChatId, artifact_type: type, content: { title, ...content }, state: {} });
    return `<artifact-marker type="${type}" id="${id}" title="${title}" stream_status="completed" />`;
  });
  wire.messages.set(savedChatId, [
    { id: 'request', role: 'user', content: 'Review upcoming renewals.' },
    { id: 'reply', role: 'assistant', content: 'Here are the materials.\n' + markers.join('\n') },
  ]);
  return wire;
}

test('weighted word cloud keeps every term readable when chat narrows', async ({ context, page }) => {
  const wire = fixture(['word_cloud']);
  wire.artifactTypes.set('word_cloud', 'inline');
  const labels = 'Onboarding Reliability Support Pricing Setup Speed Communication Value Billing Plans Stability Help'.split(' ');
  const words = labels.map((text, i) => ({ text, weight: labels.length - i }));
  wire.artifacts.set('saved-word_cloud', {
    id: 'saved-word_cloud', conversation_id: savedChatId, artifact_type: 'word_cloud', content: { words }, state: {},
  });
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await waitForChatComposer(page);
    const terms = page.locator('[data-acorn-cloud-word]');
    for (const width of [1360, 375, 1360]) {
      await page.setViewportSize({ width, height: 900 });
      await expect(terms.locator('bdi')).toHaveText(labels);
      await page.evaluate(() => document.fonts.ready.then(() => undefined));
      await expect.poll(() => terms.evaluateAll(nodes => {
        const boxes = nodes.map(node => node.getBoundingClientRect());
        return boxes.every((a, i) => a.width > 0 && a.left >= 0 && a.right <= innerWidth &&
          boxes.slice(i + 1).every(b => b.left >= a.right || b.right <= a.left || b.top >= a.bottom || b.bottom <= a.top));
      })).toBe(true);
      await expect(page.locator('[data-acorn-cloud-legend]')).toBeHidden();
    }
  } finally { await close(); }
});

function opener(page: Page, type: keyof typeof artifacts) {
  return page.getByRole('button', { name: 'Open ' + artifacts[type].title, exact: true });
}

function companion(page: Page) {
  return page.locator('acorn-panel').filter({ has: page.getByRole('button', { name: 'Close artifact', exact: true }) }).filter({ visible: true }).last();
}

async function openArtifact(page: Page, type: keyof typeof artifacts) {
  const open = opener(page, type);
  await open.focus();
  await open.press('Enter');
  return companion(page);
}

async function closeArtifact(page: Page, type: keyof typeof artifacts) {
  await page.getByRole('button', { name: 'Close artifact', exact: true }).press('Enter');
  await expect(opener(page, type)).toBeFocused();
}

test('workbooks keep scrolling inside the reader and expose the last column on narrow screens', async ({ context, page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const wire = fixture(['spreadsheet']);
  wire.artifactTypes.set('spreadsheet', 'inline');
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const reader = page.locator('acorn-workbook-reader');
    const viewport = reader.locator('[data-acorn-workbook-viewport]');
    await expect(reader.getByRole('grid')).toBeVisible();
    await expect(reader.getByRole('tab', { name: 'Forecast' })).toBeInViewport();
    const expand = page.getByRole('button', { name: 'Expand Renewal workbook' });
    await expect(expand).toBeInViewport();
    const top = (await reader.boundingBox())!.y;
    await expand.hover();
    for (const action of [expand, page.getByRole('button', { name: 'Download XLSX' })]) {
      const bounds = (await action.boundingBox())!;
      expect(top - bounds.y - bounds.height).toBeGreaterThanOrEqual(8);
    }
    expect((await reader.boundingBox())!.y).toBe(top);
    await expect(reader.getByRole('button', { name: /Show all columns/ })).toHaveCount(0);
    await expect(viewport).toHaveAttribute('data-acorn-table-scroll-fades', /right/);
    await viewport.evaluate(node => { node.scrollLeft = node.scrollWidth; });
    await expect(viewport).toHaveAttribute('data-acorn-table-scroll-fades', /left/);
    await expect(viewport).not.toHaveAttribute('data-acorn-table-scroll-fades', /right/);
  } finally { await close(); }
});

test('saved visual artifacts and workbooks open Acorn viewers from the live timeline', async ({ context, page }) => {
  const types = ['chart', 'sparkline', 'timeline', 'quiz', 'kpi_card', 'word_cloud', 'youtube_video', 'meetings', 'spreadsheet'] as const;
  await context.route('https://i.ytimg.com/**', route => route.fulfill({ body: png, contentType: 'image/png' }));
  const wire = fixture(types);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    for (const type of ['chart', 'sparkline'] as const) {
      const body = await openArtifact(page, type);
      await expect(body.locator('acorn-chart')).toBeVisible();
      await closeArtifact(page, type);
    }
    for (const [type, value] of [
      ['timeline', 'Send the renewal notice'], ['kpi_card', 'Active accounts'],
      ['word_cloud', 'Expansion'], ['meetings', 'Contract review'], ['spreadsheet', 'Forecast'],
    ] as const) {
      const body = await openArtifact(page, type);
      await expect(body.getByText(value, { exact: true }).filter({ visible: true }).first()).toBeVisible();
      if (type === 'kpi_card') {
        await expect(body.getByText('$184,250', { exact: true })).toHaveCount(1);
        await expect(body.getByRole('meter')).toHaveAttribute('aria-valuetext', '$184,250 of $200,000');
        await expect(body.getByText(/Target:/)).toHaveCount(0);
      }
      if (type === 'spreadsheet') await expect(body.locator('acorn-workbook-reader').getByText('42', { exact: true }).filter({ visible: true }).first()).toBeVisible();
      await closeArtifact(page, type);
    }
    const video = await openArtifact(page, 'youtube_video');
    await expect(video.getByRole('button', { name: /play/i })).toBeVisible();
    await closeArtifact(page, 'youtube_video');
    const quiz = await openArtifact(page, 'quiz');
    await expect(quiz.getByText('Who owns the renewal?', { exact: true })).toBeVisible();
    await quiz.getByText('Account owner', { exact: true }).click();
    const submit = quiz.getByRole('button', { name: /check|submit/i });
    if (await submit.count()) await submit.click();
    await expect(quiz.getByText('The owner reviews the agreement.', { exact: true })).toBeVisible();
    await closeArtifact(page, 'quiz');
    expect(wire.calls.some(call => call.path === '/api/v1/artifacts/types')).toBe(false);
  } finally { await close(); }
});

test('the full inline report card highlights on hover in forced colors', async ({ context, page }) => {
  await page.emulateMedia({ forcedColors: 'active' });
  const { close } = await connectLiveChat(context, page, fixture(['report']));
  try {
    await waitForChatComposer(page);
    const open = opener(page, 'report');
    const card = page.locator('[data-acorn-artifact-card]').filter({ has: open });
    await expect(open).toBeVisible();

    await page.mouse.move(0, 0);
    const resting = await card.evaluate(row => getComputedStyle(row).borderTopColor);
    await card.hover({ position: { x: 4, y: 4 } });
    await expect(card).not.toHaveCSS('border-top-color', resting);
    const hovered = await card.evaluate(row => getComputedStyle(row).borderTopColor);
    await open.hover();
    await expect(card).toHaveCSS('border-top-color', hovered);

    await page.mouse.move(0, 0);
    await expect(card).toHaveCSS('border-top-color', resting);
  } finally { await close(); }
});

test('file, image and report downloads use scoped saved resources', async ({ context, page }, info) => {
  const wire = fixture(['saved_file', 'generated_image', 'report']);
  const fetch = wire.fetcher;
  const firstExport = Promise.withResolvers<void>();
  const exports: string[] = [];
  let fileReads = 0, imageReads = 0;
  wire.fetcher = async (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    const id = url.searchParams.get('artifact_id');
    if (id === 'saved-saved_file' && url.pathname.endsWith('/attachments/notes-txt/download')) {
      if (++fileReads < 3) return Response.json({ detail: 'Temporarily unavailable' }, { status: 503 });
      return new Response('Reminder: bring renewal dates. <script>unsafe</script>', { headers: { 'Content-Type': 'text/plain' } });
    }
    if (id === 'saved-generated_image' && url.pathname.endsWith('/attachments/illustration-png/download')) {
      if (++imageReads === 1) return Response.json({ detail: 'Temporarily unavailable' }, { status: 503 });
      return new Response(png, { headers: { 'Content-Type': 'image/png' } });
    }
    if (url.pathname.endsWith('/artifacts/saved-report/download')) {
      exports.push(url.searchParams.get('format') ?? '');
      if (exports.length === 1) {
        await firstExport.promise;
        return Response.json({ detail: 'Report export is temporarily unavailable.' }, { status: 400 });
      }
      return new Response('Converted report', { headers: { 'Content-Type': 'application/octet-stream' } });
    }
    return fetch(input, init);
  };
  const { close } = await connectLiveChat(context, page, wire);
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  try {
    const file = await openArtifact(page, 'saved_file');
    await expect(file.getByText('Couldn’t load the saved file.', { exact: true })).toBeVisible();
    const recovery = file.locator('acorn-inline-alert').filter({ visible: true });
    await expect(recovery).toHaveCount(1);
    await recovery.getByRole('button', { name: 'Try again', exact: true }).press('Enter');
    await expect(file.getByText('Reminder: bring renewal dates. <script>unsafe</script>', { exact: true })).toBeVisible();
    await expect(recovery).toHaveCount(0);
    const fileDownload = page.waitForEvent('download');
    await file.locator('[slot="actions"]').getByRole('button', { name: 'Download file', exact: true }).click();
    expect((await fileDownload).suggestedFilename()).toBe('renewal.txt');
    const toast = page.locator('acorn-toast.chat-action-toast');
    await expect(toast).toHaveJSProperty('textContent', 'File download started.');
    await closeArtifact(page, 'saved_file');
    const image = await openArtifact(page, 'generated_image');
    await expect(image.getByRole('img', { name: 'Renewal illustration' })).toHaveAttribute('src', /^blob:/);
    expect(imageReads).toBe(2);
    await closeArtifact(page, 'generated_image');
    const report = await openArtifact(page, 'report');
    await expect(report.getByText('Annual renewals are on track.', { exact: true })).toBeVisible();
    const exportButton = report.locator('[slot="actions"]').getByRole('button', { name: 'Export', exact: true });
    const exportMenu = report.getByRole('menu', { name: 'Export', exact: true });
    await expect(report.getByRole('group', { name: 'Report export actions' }).getByRole('button')).toHaveCount(1);
    await expect(exportMenu).toBeHidden();
    await exportButton.press('ArrowDown');
    await expect(exportMenu.getByRole('menuitem')).toHaveText(['PDF', 'DOCX']);
    for (const item of await exportMenu.getByRole('menuitem').all()) {
      await expect(item.locator('svg[aria-hidden="true"]')).toBeVisible();
    }
    await exportMenu.press('Enter');
    await expect(exportMenu).toBeHidden();
    await expect(exportButton).toBeFocused();
    await expect(exportButton).toBeDisabled();
    await expect(exportButton).toHaveAccessibleDescription('Wait for the current export to finish.');
    await exportButton.press('Enter');
    await exportButton.press('ArrowDown');
    await expect(exportMenu).toBeHidden();
    firstExport.resolve();
    const exportFeedback = report.locator('acorn-inline-alert[data-acorn-report-region="Report export feedback"]');
    await expect(exportFeedback).toBeVisible();
    await expect(exportFeedback).toHaveAttribute('tone', 'critical');
    for (const format of ['PDF', 'DOCX']) {
      await exportButton.click();
      const download = page.waitForEvent('download');
      await exportMenu.getByRole('menuitem', { name: format, exact: true }).click();
      expect((await download).suggestedFilename()).toBe('Renewal report.' + format.toLowerCase());
      await expect(exportMenu).toBeHidden();
      await expect(exportFeedback).toBeHidden();
      await expect(toast).toHaveJSProperty('textContent', format + ' export complete.');
      await expect(toast).toBeInViewport();
    }
    expect(exports).toEqual(['pdf', 'pdf', 'docx']);
    await expect(toast).toHaveCount(0, { timeout: 6500 });
    await page.setViewportSize({ width: 390, height: 844 });
    await expect(exportFeedback).toBeHidden();
    await expect(toast).toHaveCount(0);
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(391);
    await expect(exportButton).toBeInViewport();
    await exportButton.press('ArrowDown');
    await expect(exportMenu).toBeFocused();
    await expect(exportMenu.getByRole('menuitem', { name: 'PDF', exact: true })).toBeInViewport();
    await expect(exportMenu.getByRole('menuitem', { name: 'DOCX', exact: true })).toBeInViewport();
    await page.screenshot({ path: info.outputPath('saved-report-narrow.png') });
    await exportMenu.press('Escape');
    await expect(exportMenu).toBeHidden();
    await expect(exportButton).toBeFocused();
    expect(errors).toEqual([]);
  } finally {
    firstExport.resolve();
    await close();
  }
});

test('saved PDFs render in the companion using the packaged Acorn PDF worker', async ({ context, page }) => {
  const wire = fixture(['saved_file']);
  wire.artifacts.get('saved-saved_file')!.content = {
    title: artifacts.saved_file.title, file_id: 'notes-pdf', name: 'renewal.pdf', content_type: 'application/pdf',
  };
  const fetch = wire.fetcher;
  wire.fetcher = (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    if (url.pathname.endsWith('/attachments/notes-pdf/download') && url.searchParams.get('artifact_id') === 'saved-saved_file') {
      return Promise.resolve(new Response(samplePdf(), { headers: { 'Content-Type': 'application/pdf' } }));
    }
    return fetch(input, init);
  };
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const file = await openArtifact(page, 'saved_file');
    await expect(file.locator('acorn-document-reader canvas')).toBeVisible({ timeout: 20_000 });
    const controls = file.getByRole('group', { name: 'Document controls' });
    await expect(controls.getByText('1 / 1', { exact: true })).toBeVisible();
    await expect(file.getByRole('button', { name: 'Page text', exact: true })).toHaveCount(0);
    await expect(file.getByRole('region', { name: 'Selected page text' })).toBeAttached();
    const download = file.getByRole('button', { name: 'Download file' });
    const expand = file.getByRole('button', { name: 'Expand artifact panel' });
    const [left, right] = await Promise.all([download.boundingBox(), expand.boundingBox()]);
    expect(Math.abs(left!.y - right!.y)).toBeLessThan(4);
    expect(right!.x - left!.x - left!.width).toBeGreaterThanOrEqual(0);
    expect(right!.x - left!.x - left!.width).toBeLessThanOrEqual(16);
    await closeArtifact(page, 'saved_file');
  } finally { await close(); }
});

test('live Chat uses dedicated read-only draft viewers', async ({ context, page }) => {
  const types = ['draft_skill', 'draft_tool', 'draft_artifact_renderer'] as const;
  const wire = fixture(types);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    for (const [type, value] of [
      ['draft_skill', 'Review contract dates.'], ['draft_tool', 'Return the current renewal status.'],
      ['draft_artifact_renderer', 'Renewal renderer preview'],
    ] as const) {
      const body = await openArtifact(page, type);
      await expect(body.getByText(value, { exact: true }).filter({ visible: true }).first()).toBeVisible();
      await expect(body.getByRole('button', { name: /^(save|create|register|discard)/i })).toBeHidden();
      if (type === 'draft_tool') {
        const tabs = body.getByRole('tablist', { name: 'Tool sections' });
        const gap = async (content: Locator) => {
          const bottom = await tabs.evaluate(el => el.getBoundingClientRect().bottom);
          return (await content.evaluate(el => el.getBoundingClientRect().top)) - bottom;
        };
        const overviewGap = await gap(body.getByText(value, { exact: true }));
        expect(overviewGap).toBeGreaterThan(0);
        await expect(body.getByText('Required', { exact: true })).toBeVisible();
        await expect(body.getByRole('rowheader', { name: /account/ })).toBeVisible();
        await body.getByRole('button', { name: 'JSON schema' }).click();
        await expect(body.getByRole('region', { name: 'Tool input schema' })).toContainText('properties');
        await body.getByRole('tab', { name: 'Code' }).click();
        await expect(body.getByRole('region', { name: 'Tool source' })).toContainText('renewal_status');
        expect(await gap(body.getByRole('tabpanel', { name: 'Code' }).locator('acorn-code-viewer'))).toBeCloseTo(overviewGap, 0);
      }
      if (type === 'draft_skill') {
        await expect(body.getByRole('heading', { name: 'Renewal steps' })).toBeVisible();
        await body.getByRole('tab', { name: 'Files · 2' }).click();
        await body.getByRole('treeitem', { name: 'review.md' }).click();
        await expect(body.getByRole('heading', { name: 'Approval' })).toBeVisible();
        await body.getByRole('radio', { name: 'Source' }).click();
        await expect(body.getByText('Verify **dates**.', { exact: false }).first()).toBeVisible();
        await body.getByRole('radio', { name: 'Rendered' }).click();
        await expect(body.getByRole('heading', { name: 'Approval' })).toBeVisible();
      }
      await closeArtifact(page, type);
    }
    expect(wire.calls.filter(call => ['POST', 'PATCH', 'DELETE'].includes(call.method) && /\/(artifacts|skills|tools)\b/.test(call.path))).toEqual([]);
  } finally { await close(); }
});

downloadTest('HTML canvas embeds native and saved figures in its sandbox and offline download', async ({page, context}) => {
  const wire = fixture(['html_canvas']);
  wire.artifactTypes.set('html_canvas', 'inline');
  const canvas = wire.artifacts.get('saved-html_canvas')!;
  const native = { type: 'bar', categories: ['Jan', 'Feb'], series: [{name: 'Sales', data: [2, 5]}] };
  const table = { title: 'Accounts', content: { dataset: artifacts.chart.content.dataset } };
  const kpi = { title: 'Metrics', content: { kpis: [
    { title: 'Orders', value: 42, unit: 'orders' }, { title: 'Growth', value: 12, unit: '%' },
  ] } };
  const references = { chart: artifacts.chart, kpi_card: kpi, generated_image: artifacts.generated_image, table };
  let html = `<style>.generated_image img{height:40px!important}</style><figure data-chart='${JSON.stringify(native)}'></figure>`;
  for (const [type, {title, content}] of Object.entries(references)) {
    const id = 'art_' + type;
    wire.artifacts.set(id, {id, conversation_id: savedChatId, artifact_type: type, content_hash: id, content: {title, ...content}, state: {}});
    html += `<figure class="${type}" data-artifact="${id}"></figure>`;
  }
  canvas.content = {title: 'Renewal canvas', html};
  const fetch = wire.fetcher;
  wire.fetcher = async (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    if (url.pathname.endsWith('/attachments/illustration-png/download') && url.searchParams.get('artifact_id') === 'art_generated_image') {
      return new Response(png, {headers: {'Content-Type': 'image/png'}});
    }
    return fetch(input, init);
  };
  const {close} = await connectLiveChat(context, page, wire);
  try {
    const view = page.locator('[data-media-kind=html_canvas][data-media-inspection]').first();
    const inner = view.frameLocator('iframe').frameLocator('iframe');
    await expect(inner.locator('figure img:visible')).toHaveCount(1);
    const charts = view.locator('acorn-chart');
    await expect(charts).toHaveCount(2);
    await charts.first().locator('[data-chart-plot]').press('End');
    const tooltip = charts.first().locator('[data-chart-inspection-tooltip]');
    await expect(tooltip).toContainText('Feb');
    await expect(tooltip).toContainText('5');
    await charts.first().locator('[data-chart-plot]').press('ArrowLeft');
    await expect(tooltip).toContainText('Jan');
    await charts.first().locator('[data-chart-plot]').press('Escape');
    await expect(inner.locator('td').first()).toHaveText('January');
    await expect(inner.locator('strong')).toHaveText(['42', '12%']);
    await page.setViewportSize({width: 375, height: 900});
    await expect.poll(() => inner.locator('table').evaluate(table =>
      table.getBoundingClientRect().bottom <= table.ownerDocument.documentElement.clientHeight,
    )).toBe(true);
    const downloaded = page.waitForEvent('download');
    await view.getByRole('button', {name: 'Download HTML canvas'}).click();
    const source = await readFile(await (await downloaded).path(), 'utf8');
    expect(source).toContain('data:image/png;base64,');
    expect(source).toContain('12%');
    expect(source).toContain('data:image/svg+xml;base64,');
    await view.getByRole('button', {name:'Open HTML canvas in larger view'}).click();
    const expanded = page.locator('[data-acorn-dialog-content]').filter({has:page.locator('iframe')}).last();
    await expanded.getByRole('radio', {name:'Source'}).check();
    await expect(expanded.locator('acorn-code-viewer')).toHaveJSProperty('content', html);
    await expect(expanded.locator('iframe')).toBeHidden();
    await expanded.getByRole('radio', {name:'Preview'}).check();
    await expect(expanded.locator('acorn-chart').first()).toBeVisible();
    expect(source).not.toContain('data-artifact=');
  } finally { await close(); }
});

test('HTML canvas cannot read a figure from another conversation', async ({page, context}) => {
  const wire = fixture(['html_canvas']);
  wire.artifactTypes.set('html_canvas', 'inline');
  wire.artifacts.get('saved-html_canvas')!.content = {title: 'Renewal canvas', html: '<figure data-artifact="art_private"></figure>'};
  wire.artifacts.set('art_private', {id:'art_private',conversation_id:'other',artifact_type:'kpi_card',content:artifacts.kpi_card.content,state:{}});
  const {close} = await connectLiveChat(context, page, wire);
  try {
    await expect(page.getByText('A referenced artifact is unavailable in this conversation.')).toBeVisible();
    await expect(page.getByRole('button', {name: 'Download HTML canvas'})).toBeDisabled();
  } finally { await close(); }
});
test('worksheet changes save only authored inputs and guard destructive changes', async ({ context, page }) => {
  const wire = fixture(['spreadsheet']);
  const id = 'saved-spreadsheet';
  const original = artifacts.spreadsheet.content;
  const title = artifacts.spreadsheet.title;
  let revision = '2026-12-24T12:00:00Z';
  const saved = (content: unknown) => ({ id, conversation_id: savedChatId, artifact_type: 'spreadsheet', content_hash: revision, updated_at: revision, content, state: {} });
  wire.artifacts.set(id, saved({ title, ...original }));
  const writes: unknown[] = [];
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await context.route('**/artifacts/saved-spreadsheet/content', async route => {
      const body = route.request().postDataJSON();
      writes.push(body);
      if (body.expectedUpdatedAt !== revision) return route.fulfill({ status: 409, json: { detail: 'Workbook changed' } });
      revision = writes.length === 1 ? '2026-12-24T12:01:00Z' : '2026-12-24T12:02:00Z';
      const sheets = body.content.sheets.map(({ name }: { name: string }) => name === 'Forecast'
        ? original.calculation.sheets[0] : { name, row_count: 1, column_count: 1, cells: {} });
      const updated = saved({ ...body.content, calculation: { sheets } });
      wire.artifacts.set(id, updated);
      await route.fulfill({ json: updated });
    });
    await waitForChatComposer(page);
    const button = (name: string) => page.getByRole('button', { name, exact: true });
    const open = button('Open Renewal workbook');
    const manage = button('Manage worksheets');
    const notes = page.getByRole('tab', { name: 'Notes' });
    await open.click();
    await manage.click();
    await expect(button('Delete Forecast')).toHaveCount(0);
    const input = page.getByRole('textbox', { name: 'New worksheet name' });
    await input.fill('forecast');
    await input.press('Enter');
    await expect(page.getByText('A worksheet already has this name.')).toBeVisible();
    await input.fill('Notes');
    await button('Add worksheet').click();
    await expect(notes).toBeVisible();
    expect(writes).toEqual([{ content: { title, sheets: [...original.sheets, { name: 'Notes', cells: {} }] }, expectedUpdatedAt: '2026-12-24T12:00:00Z' }]);
    await button('Close artifact').click();
    await open.click();
    await notes.click();
    await manage.click();
    await button('Delete Notes').click();
    await button('Cancel').click();
    await expect(notes).toBeVisible();
    expect(writes).toHaveLength(1);
    await manage.click();
    await button('Delete Notes').click();
    await button('Delete worksheet').click();
    await expect(page.getByRole('tab', { name: 'Forecast' })).toHaveAttribute('aria-selected', 'true');
    await expect(notes).toHaveCount(0);
    expect(writes[1]).toEqual({ content: { title, sheets: original.sheets }, expectedUpdatedAt: '2026-12-24T12:01:00Z' });

    revision = '2026-12-24T12:03:00Z';
    await manage.click();
    await input.fill('Outdated');
    await button('Add worksheet').click();
    await expect(page.getByText(/Couldn’t confirm the new worksheet/)).toBeVisible();
    await page.getByRole('dialog', { name: 'Check the workbook' }).getByRole('button', { name: 'Close', exact: true }).last().click();
    await expect(page.getByRole('tab', { name: 'Forecast' })).toBeVisible();
    await expect(page.getByRole('tab', { name: 'Outdated' })).toHaveCount(0);
    expect(writes).toHaveLength(3);
  } finally { await close(); }
});

test('spreadsheet sorts and filters visible rows while editing original coordinates and preserving formulas', async ({ context, page }) => {
  const wire = fixture(['spreadsheet']);
  const id = 'saved-spreadsheet', title = 'Renewal workbook';
  const cells = {
    A1: { value: 'Region' }, B1: { value: 'Sales' }, A2: { value: 'West' }, B2: { value: 100, number_format: '$#,##0' },
    A3: { value: 'East' }, B3: { value: 120 }, A4: { value: 'Spain' }, B4: { value: 10 },
    A5: { value: 'Total' }, B5: { formula: '=SUM(B2:B4)' },
  };
  function saved(amount: number, revision: string) {
    const inputs = { ...cells, B2: { ...cells.B2, value: amount } };
    const calculated = { ...inputs, B2: { value: amount, display: '$' + amount }, B5: { value: amount + 130 } };
    return {
      id, conversation_id: savedChatId, artifact_type: 'spreadsheet', updated_at: revision, content_hash: revision, state: {},
      content: { title, sheets: [{ name: 'Forecast', cells: inputs }],
        calculation: { sheets: [{ name: 'Forecast', row_count: 5, column_count: 2, cells: calculated }] } },
    };
  }
  const revision = '2026-12-24T12:00:00Z';
  wire.artifacts.set(id, saved(100, revision));
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const writes: unknown[] = [];
    await context.route('**/artifacts/saved-spreadsheet/content', async route => {
      writes.push(route.request().postDataJSON());
      const result = saved(150, '2026-12-24T12:01:00Z');
      wire.artifacts.set(id, result);
      await route.fulfill({ json: result });
    });
    await waitForChatComposer(page);
    const panel = await openArtifact(page, 'spreadsheet');
    const reader = panel.locator('acorn-workbook-reader');
    const cell = (address: string) => reader.locator('[data-acorn-workbook-cell="' + address + '"]');
    await cell('A2').hover();
    await page.mouse.down();
    await cell('B4').hover();
    await page.mouse.up();
    await expect(reader.locator('td[aria-selected=true]')).toHaveCount(6);
    await expect(reader.getByRole('status').filter({ hasText: 'Sum 230' })).toBeVisible();
    const action = (name: string) => reader.getByRole('button', { name, exact: true }).click();
    await cell('B2').click();
    await page.keyboard.press('Control+Space');
    await expect(reader.getByLabel('Selected cell', { exact: true })).toHaveValue('B1:B5');
    await cell('B2').click();
    await action('Freeze panes');
    await action('Freeze at B2');
    await action('Sort and filter column B');
    await action('Sort descending');
    await action('Sort and filter column A');
    await reader.getByRole('checkbox', { name: 'Spain' }).uncheck();
    await action('Apply');
    const rows = reader.locator('[data-acorn-workbook-grid] > tbody > tr');
    await expect(rows).toHaveCount(4);
    await action('Sort and filter column B');
    await reader.getByRole('combobox', { name: 'Filter by' }).click();
    await page.getByRole('option', { name: 'Less than' }).click();
    await reader.getByLabel('Value', { exact: true }).fill('110');
    await action('Apply');
    await expect(rows).toHaveCount(2);
    await expect(rows.nth(1)).toContainText('West');
    await action('Sort and filter column B');
    await action('Clear filter');
    await expect(rows).toHaveCount(4);
    await expect(rows.nth(3)).toContainText('West');
    const viewport = reader.locator('[data-acorn-workbook-viewport]');
    const left = (await cell('A1').boundingBox())!.x;
    await viewport.evaluate(el => { el.scrollLeft = 180; });
    await expect.poll(async () => (await cell('A1').boundingBox())!.x).toBeCloseTo(left);
    await viewport.evaluate(el => { el.scrollLeft = 0; });
    await cell('B2').click();
    await page.keyboard.type('150');
    await expect(cell('B2').getByRole('textbox')).toHaveValue('150');
    await expect(reader.getByRole('textbox', { name: 'Formula bar' })).toHaveValue('150');
    await reader.getByRole('textbox', { name: 'Edit B2' }).press('Enter');
    await expect(cell('B5')).toHaveText('280');
    await expect(rows.nth(2)).toContainText('West');
    expect(writes).toEqual([{ expectedUpdatedAt: revision, content: { title, sheets: [
      { name: 'Forecast', cells: { ...cells, B2: { value: 150, number_format: '$#,##0' } } },
    ] } }]);
  } finally { await close(); }
});
