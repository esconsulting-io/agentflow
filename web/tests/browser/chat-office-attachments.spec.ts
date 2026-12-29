import { readdir, readFile } from 'node:fs/promises';
import { expect, test, type Locator, type Page } from '@playwright/test';
import { unzipSync, zipSync } from 'fflate';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat } from './chat-live-fixture';
import { openChatAttachmentFileChooser } from './upload-dialogs';

test.use({ acceptDownloads: true });

const word = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document';
const xlsx = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet';
const xls = 'application/vnd.ms-excel';
const fileId = '10000000-0000-4000-8000-000000000040';
const messageId = '10000000-0000-4000-8000-000000000041';
const artifactId = '10000000-0000-4000-8000-000000000042';
const fromFixture = (name: string) => readFile(new URL(`../fixtures/chat-office/${name}`, import.meta.url));

function officeWire(entry: 'draft' | 'sent' | 'saved', name: string, mime: string, bytes: Buffer) {
  const wire = sdkChatApi();
  wire.enableAttachments();
  if (entry === 'sent') {
    wire.messages.set(savedChatId, [{
      id: messageId, role: 'user', content: 'Review the renewal files.', attachments: [
        { file_id: fileId, original_name: name, content_type: mime, file_size: bytes.length },
      ],
    }]);
  } else if (entry === 'saved') {
    wire.artifacts.set(artifactId, {
      id: artifactId, conversation_id: savedChatId, artifact_type: 'saved_file',
      content: { title: name, file_id: fileId, name, content_type: mime }, state: {},
    });
    wire.messages.set(savedChatId, [{
      id: 'office-answer', role: 'assistant',
      content: `Here is the file. <artifact-marker type="saved_file" id="${artifactId}" title="${name}" stream_status="complete" has_renderable_payload="true" />`,
    }]);
  }
  const scope = entry === 'sent' ? `?message_id=${messageId}` : `?artifact_id=${artifactId}`;
  const reads: string[] = [];
  const exportRequests: string[] = [];
  const fetch = wire.fetcher;
  wire.fetcher = async (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    if (url.pathname.endsWith('/attachments/policy')) {
      return Response.json({ max_file_size_bytes: 16 * 1024 * 1024, max_file_count: 2, max_context_tokens_per_file: 4000 });
    }
    if (url.pathname.endsWith(`/attachments/${fileId}/download`)) {
      reads.push(url.search);
      return entry !== 'draft' && url.search === scope ? new Response(bytes as BodyInit, { headers: { 'Content-Type': mime } })
        : new Response(null, { status: 403 });
    }
    if (/\/artifacts\/[^/]+\/download$/.test(url.pathname)) exportRequests.push(url.pathname);
    return fetch(input, init);
  };
  return { wire, scope, reads, exportRequests };
}

async function stage(page: Page, name: string, bytes: Buffer) {
  await page.getByRole('button', { name: 'Add to message', exact: true }).click();
  await (await openChatAttachmentFileChooser(page)).setFiles({ name, mimeType: 'application/octet-stream', buffer: bytes });
  const opener = page.getByRole('button', { name: `Inspect ${name}`, exact: true });
  await expect(opener).toBeEnabled();
  return opener;
}

function companion(page: Page, name: string) {
  return page.getByRole('heading', { name, exact: true }).locator('xpath=ancestor::acorn-panel[1]');
}

async function verifyOriginal(page: Page, panel: Locator, name: string, bytes: Buffer) {
  const button = panel.getByRole('button', { name: 'Download file', exact: true });
  await expect(button).toBeEnabled();
  const [download] = await Promise.all([page.waitForEvent('download'), button.press('Enter')]);
  expect(download.suggestedFilename()).toBe(name);
  expect(await readFile(await download.path())).toEqual(bytes);
}

const files = [
  { format: 'Word', name: 'renewal-brief.docx', mime: word },
  { format: 'Excel XLSX', name: 'renewal-attachment.xlsx', mime: xlsx },
  { format: 'Excel XLS', name: 'renewal-attachment.xls', mime: xls },
];

for (const file of files) {
  for (const entry of ['draft', 'sent', 'saved'] as const) {
    test(`${entry} ${file.format} opens a read-only preview and downloads the original`, async ({ context, page }, info) => {
      const bytes = await fromFixture(file.name);
      const { wire, scope, reads, exportRequests } = officeWire(entry, file.name, file.mime, bytes);
      const { close } = await connectLiveChat(context, page, wire);
      try {
        if (entry === 'draft') await page.setViewportSize({ width: 1440, height: 900 });
        if (entry === 'sent') {
          await expect(page.getByText('Review the renewal files.')).toBeVisible();
          await page.reload();
        }
        const opener = entry === 'draft' ? await stage(page, file.name, bytes)
          : page.getByRole('button', { name: `Open ${file.name}`, exact: true });
        await expect(opener).toBeVisible();
        expect(reads).toEqual([]);
        await opener.press('Enter');
        const panel = companion(page, file.name);
        if (file.format === 'Word') {
          await expect(panel.getByRole('heading', { name: 'Quarterly renewal brief' })).toBeVisible();
          await expect(panel.locator('strong')).toHaveText('renewal dates');
          await expect(panel.getByRole('listitem').filter({ hasText: 'Review open contracts' })).toBeVisible();
          await expect(panel.getByRole('table').getByRole('cell', { name: 'March 12' })).toBeVisible();
          await expect(panel.getByRole('img', { name: 'Renewal overview chart' })).toBeVisible();
          await expect(panel.getByRole('textbox')).toHaveCount(0);
        } else {
          const forecast = panel.getByRole('grid', { name: 'Forecast', exact: true });
          await expect(forecast).toHaveAttribute('aria-readonly', 'true');
          await expect(forecast.getByRole('gridcell', { name: 'A2: 1,234.50', exact: true })).toBeVisible();
          await forecast.getByRole('gridcell', { name: 'B1: 42', exact: true }).click();
          await expect(panel.getByRole('region', { name: 'Cell formula' })).toContainText('=6*7');
          await expect(panel.getByRole('region', { name: 'Cell value' })).toHaveText('42');
          const forecastTab = panel.getByRole('tab', { name: 'Forecast', exact: true });
          await forecastTab.press('ArrowRight');
          const inputsTab = panel.getByRole('tab', { name: 'Inputs', exact: true });
          await expect(inputsTab).toBeFocused();
          await inputsTab.press('Enter');
          await expect(panel.getByRole('grid', { name: 'Inputs', exact: true }).getByRole('gridcell', { name: 'A1: Current contracts', exact: true })).toBeVisible();
          await forecastTab.press('Enter');
          const address = panel.getByRole('textbox', { name: 'Selected cell' });
          await address.fill('C120');
          await address.press('Enter');
          await expect(panel.getByRole('region', { name: 'Cell value' })).toHaveText('Late renewal');
          if (file.mime === xlsx) {
            await address.fill('C2');
            await address.press('Enter');
            await expect(panel.getByRole('region', { name: 'Cell formula' })).toContainText('=SUM(Inputs!B2)');
            await expect(panel.getByRole('region', { name: 'Cell value' })).toHaveText('No saved formula result');
          }
        }
        if (entry === 'draft') {
          if (file.format !== 'Word') {
            const address = panel.getByRole('textbox', { name: 'Selected cell' });
            await address.fill('B1');
            await address.press('Enter');
          }
          await page.screenshot({ path: info.outputPath('office-desktop.png') });
          await page.setViewportSize({ width: 390, height: 844 });
          await expect(panel.getByRole('button', { name: 'Download file', exact: true })).toBeInViewport();
          if (file.format !== 'Word') {
            await expect(panel.getByRole('tab', { name: 'Inputs', exact: true })).toBeInViewport();
          }
          await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(391);
          await page.screenshot({ path: info.outputPath('office-narrow.png') });
        }
        await verifyOriginal(page, panel, file.name, bytes);
        expect(reads).toEqual(entry === 'draft' ? [] : [scope]);
        expect(exportRequests).toEqual([]);
        await panel.getByRole('button', { name: entry === 'saved' ? 'Close artifact' : 'Close file preview', exact: true }).press('Enter');
        await expect(opener).toBeFocused();
      } finally {
        await close();
      }
    });
  }
}

test('Word skips external images and renders unsafe link text without a link', async ({ context, page }) => {
  const name = 'renewal-brief-external.docx';
  const bytes = await fromFixture(name);
  const { wire } = officeWire('draft', name, word, bytes);
  const externalRequests: string[] = [];
  await context.route('https://attachment-preview-test.invalid/**', async route => {
    externalRequests.push(route.request().url());
    await route.abort();
  });
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await (await stage(page, name, bytes)).press('Enter');
    const panel = companion(page, name);
    await expect(panel.getByText('Untrusted reference', { exact: true })).toBeVisible();
    await expect(panel.getByRole('link', { name: 'Untrusted reference' })).toHaveCount(0);
    await expect(panel.getByRole('img', { name: 'External chart' })).toHaveCount(0);
    await verifyOriginal(page, panel, name, bytes);
    expect(externalRequests).toEqual([]);
  } finally {
    await close();
  }
});

test('invalid and over-budget Office attachments preserve their original downloads', async ({ context, page }) => {
  const compressed = await fromFixture('renewal-brief.docx');
  const files = unzipSync(compressed);
  const oversized = Buffer.from(zipSync({
    ...files,
    'word/preview-notes.xml': new Uint8Array(24 * 1024 * 1024),
  }, { level: 1 }));
  const corrupt = Buffer.from('The workbook upload is incomplete.');
  const { wire } = officeWire('draft', 'Long renewal brief.docx', word, oversized);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    for (const [name, bytes] of [['Long renewal brief.docx', oversized], ['Damaged forecast.xls', corrupt]] as const) {
      await (await stage(page, name, bytes)).press('Enter');
      const panel = companion(page, name);
      await expect(panel.getByText('Couldn’t preview this file. Download it to open it.')).toBeVisible();
      await expect(panel.getByRole('grid')).toHaveCount(0);
      await expect(panel.getByRole('heading', { name: 'Quarterly renewal brief' })).toHaveCount(0);
      await expect(panel.getByRole('button', { name: 'Try again' })).toBeHidden();
      await verifyOriginal(page, panel, name, bytes);
      await panel.getByRole('button', { name: 'Close file preview' }).press('Enter');
    }
  } finally {
    await close();
  }
});

async function controlOfficeWorker(page: Page, action: 'hold' | 'deny') {
  const assets = new URL('./assets/', import.meta.resolve('@es-agentflow/acorn-ui-agentflow'));
  const files = (await readdir(assets)).filter(file => /^chat-office-attachment\.worker[-.].*\.js$/.test(file));
  expect(files).toHaveLength(1);
  const source = await readFile(new URL(files[0]!, assets), 'base64');
  const requested = Promise.withResolvers<void>();
  const release = Promise.withResolvers<void>();
  await page.exposeFunction('waitForOfficePreview', () => {
    requested.resolve();
    return release.promise;
  });
  await page.addInitScript(({ action, inline }) => {
    const BrowserWorker = globalThis.Worker;
    globalThis.Worker = class extends BrowserWorker {
      constructor(url: string | URL, options?: WorkerOptions) {
        const office = String(url) === inline || /\/chat-office-attachment\.worker[-.]/.test(String(url));
        if (office && action === 'deny') throw new DOMException('Worker unavailable.', 'SecurityError');
        super(url, options);
        if (!office) return;
        const post = this.postMessage.bind(this);
        this.postMessage = (input: unknown) => {
          const bridge = window as Window & { waitForOfficePreview?: () => Promise<void> };
          void bridge.waitForOfficePreview!().then(() => post(input));
        };
      }
    };
  }, { action, inline: 'data:text/javascript;base64,' + source });
  return { requested, release };
}

test('switching attachments during Word preparation keeps the current file selected', async ({ context, page }) => {
  const name = 'renewal-brief.docx';
  const bytes = await fromFixture(name);
  const { wire } = officeWire('draft', name, word, bytes);
  const { requested, release } = await controlOfficeWorker(page, 'hold');
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await (await stage(page, name, bytes)).press('Enter');
    const document = companion(page, name);
    await requested.promise;
    await expect(document.getByText('Loading document')).toBeVisible();
    await verifyOriginal(page, document, name, bytes);
    const notes = Buffer.from('Review the owners before Friday.');
    await (await stage(page, 'Review notes.txt', notes)).press('Enter');
    const current = companion(page, 'Review notes.txt');
    await expect(current.getByText(notes.toString())).toBeVisible();
    release.resolve();
    await expect(document).toHaveCount(0);
    await verifyOriginal(page, current, 'Review notes.txt', notes);
  } finally {
    release.resolve();
    await close();
  }
});

test('a legacy workbook still opens when the saved metadata names the modern Excel MIME type', async ({ context, page }) => {
  const name = 'renewal-attachment.xls';
  const bytes = await fromFixture(name);
  const { wire, scope, reads } = officeWire('saved', name, xlsx, bytes);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await page.getByRole('button', { name: `Open ${name}`, exact: true }).press('Enter');
    const panel = companion(page, name);
    const forecast = panel.getByRole('grid', { name: 'Forecast', exact: true });
    await expect(forecast.getByRole('gridcell', { name: 'B1: 42', exact: true })).toBeVisible();
    await verifyOriginal(page, panel, name, bytes);
    expect(reads).toEqual([scope]);
  } finally {
    await close();
  }
});

async function workbookWithMergedHeader(ranges: readonly string[]) {
  const parts = unzipSync(await fromFixture('renewal-attachment.xlsx'));
  const path = 'xl/worksheets/sheet1.xml';
  const xml = new TextDecoder().decode(parts[path]);
  const merges = ranges.map(range => `<mergeCell ref="${range}"/>`).join('');
  parts[path] = new TextEncoder().encode(xml
    .replace('</sheetData>', '<row r="121"><c r="A121" t="inlineStr"><is><t>Renewal summary</t></is></c></row></sheetData>')
    .replace('ref="A1:C120"', 'ref="A1:C121"')
    .replace('<printOptions', `<mergeCells count="${ranges.length}">${merges}</mergeCells><printOptions`));
  return Buffer.from(zipSync(parts));
}

test('Excel keeps a merged header across its original cell range', async ({ context, page }) => {
  const name = 'Renewal summary.xlsx';
  const bytes = await workbookWithMergedHeader(['A121:C121']);
  const { wire } = officeWire('draft', name, xlsx, bytes);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await (await stage(page, name, bytes)).press('Enter');
    const panel = companion(page, name);
    const address = panel.getByRole('textbox', { name: 'Selected cell' });
    await address.fill('B121');
    await address.press('Enter');
    await expect(panel.getByRole('gridcell', { name: 'A121: Renewal summary' })).toHaveAttribute('colspan', '3');
    await expect(panel.getByRole('region', { name: 'Cell value' })).toHaveText('Renewal summary');
    await verifyOriginal(page, panel, name, bytes);
  } finally {
    await close();
  }
});

test('a workbook with conflicting merged ranges can still be downloaded', async ({ context, page }) => {
  const name = 'Renewal summary.xlsx';
  const bytes = await workbookWithMergedHeader(['A121:C121', 'B121:C121']);
  const { wire } = officeWire('draft', name, xlsx, bytes);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await (await stage(page, name, bytes)).press('Enter');
    const panel = companion(page, name);
    await expect(panel.getByText('Couldn’t preview this file. Download it to open it.')).toBeVisible();
    await expect(panel.getByRole('grid')).toHaveCount(0);
    await expect(panel.getByRole('button', { name: 'Try again' })).toBeHidden();
    await verifyOriginal(page, panel, name, bytes);
  } finally {
    await close();
  }
});

test('Office download remains available when the browser cannot start the preview worker', async ({ context, page }) => {
  const name = 'renewal-brief.docx';
  const bytes = await fromFixture(name);
  await controlOfficeWorker(page, 'deny');
  const { wire } = officeWire('draft', name, word, bytes);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await (await stage(page, name, bytes)).press('Enter');
    const panel = companion(page, name);
    await expect(panel.getByText('Couldn’t preview this file. Download it to open it.')).toBeVisible();
    await expect(panel.getByRole('button', { name: 'Try again' })).toBeHidden();
    await verifyOriginal(page, panel, name, bytes);
  } finally {
    await close();
  }
});

test('Word displays still images for embedded animations', async ({ context, page }) => {
  const name = 'renewal-indicators.docx';
  const bytes = await fromFixture(name);
  const { wire } = officeWire('draft', name, word, bytes);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await (await stage(page, name, bytes)).press('Enter');
    const panel = companion(page, name);
    for (const alt of ['Renewal indicator', 'Review indicator']) {
      const image = panel.getByRole('img', { name: alt, exact: true });
      await expect(image).toBeVisible();
      const src = await image.getAttribute('src');
      expect(src).toMatch(/^data:image\/png;base64,/);
      expect(Buffer.from(src!.split(',')[1]!, 'base64').includes(Buffer.from('acTL'))).toBe(false);
    }
    await verifyOriginal(page, panel, name, bytes);
  } finally {
    await close();
  }
});
