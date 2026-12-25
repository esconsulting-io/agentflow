import { execFileSync } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import { expect, test, type Page } from '@playwright/test';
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
  chart: { title: 'Renewal chart', content: { categories: ['January', 'February'], series: [{ name: 'Renewals', type: 'bar', data: [5, 7] }] } },
  sparkline: { title: 'Renewal trend', content: { values: [5, 7, 8] } },
  timeline: { title: 'Renewal timeline', content: { items: [{ title: 'Send the renewal notice', status: 'current', date: '2026-11-23' }] } },
  quiz: { title: 'Renewal quiz', content: { questions: [{ question: 'Who owns the renewal?', options: ['Account owner', 'Recruiter'], correct: 0, explanation: 'The owner reviews the agreement.' }] } },
  kpi_card: { title: 'Renewal metrics', content: { kpis: [{ title: 'Active accounts', value: 42, change: 3, trend: 'up' }] } },
  word_cloud: { title: 'Renewal themes', content: { words: [{ text: 'Expansion', weight: 9 }, { text: 'Retention', weight: 6 }] } },
  youtube_video: { title: 'Renewal walkthrough', content: { videoId: 'dQw4w9WgXcQ', channel: 'Renewal team' } },
  generated_image: { title: 'Renewal illustration', content: { image_file_id: 'illustration-png', filename: 'renewal.png', width: 1, height: 1 } },
  meetings: { title: 'Renewal meetings', content: { meetings: [{ name: 'Contract review', startDateTime: '2026-11-23T15:00:00Z', endDateTime: '2026-11-23T15:30:00Z', timezone: 'America/New_York' }] } },
  saved_file: { title: 'Renewal notes', content: { file_id: 'notes-txt', name: 'renewal.txt', content_type: 'text/plain' } },
  spreadsheet: { title: 'Renewal workbook', content: {
    sheets: [{ name: 'Forecast', cells: { A1: { formula: '=6*7' } } }],
    calculation: { sheets: [{ name: 'Forecast', row_count: 3, column_count: 2, cells: { A1: { display: '42', value: 42 } } }] },
  } },
  draft_skill: { title: 'Renewal skill draft', content: { name: 'renewal-review', description: 'Review contract dates.', body: '# Renewal steps\n\nCheck the approval period.' } },
  draft_tool: { title: 'Renewal tool draft', content: { name: 'renewal_status', description: 'Return the current renewal status.', function_code: 'export function renewal_status() { return "current"; }', args_schema: { type: 'object' } } },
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
    await expect(file.getByText('1 / 1', { exact: true })).toBeVisible();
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
      await closeArtifact(page, type);
    }
    expect(wire.calls.filter(call => ['POST', 'PATCH', 'DELETE'].includes(call.method) && /\/(artifacts|skills|tools)\b/.test(call.path))).toEqual([]);
  } finally { await close(); }
});
