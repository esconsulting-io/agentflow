import { readFile } from 'node:fs/promises';
import { expect, test, type Locator } from '@playwright/test';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat } from './chat-live-fixture';

test.use({ acceptDownloads: true });

const cells = (row: Locator) => row.getByRole('rowheader').or(row.getByRole('cell'));
const additionalRows = Array.from({ length: 9 }, (_, index) => [`10${index}`, 'Westfield ' + (index + 1), 'West', 'Annual renewal']);
const csvFixtures = [
  {
    name: 'renewals.csv',
    mime: 'application/octet-stream',
    csv: ['\uFEFF', ',Account,Account,Notes', '001,"Acme, Inc.",North,"Needs ""legal"" review"', '002,Globex,South,"line one\r\nline two"', ',,,',
      ...additionalRows.map(row => row.join(',')), ''].join('\r\n'),
    headers: ['Column 1', 'Account', 'Account', 'Notes'],
    rows: [['001', 'Acme, Inc.', 'North', 'Needs "legal" review'], ['002', 'Globex', 'South', 'line one line two'], ...additionalRows],
    retry: true,
  },
  {
    name: 'regional-renewals',
    downloadName: 'regional-renewals.csv',
    mime: 'text/csv; charset=utf-8',
    csv: '0;Account;Notes\n003;Example Co;"literal <script> text; no markup"\n',
    headers: ['0', 'Account', 'Notes'],
    rows: [['003', 'Example Co', 'literal <script> text; no markup']],
  },
];

for (const fixture of csvFixtures) {
  test(`opens ${fixture.name} as a table and downloads the original file`, async ({ context, page }, info) => {
    const wire = sdkChatApi();
    const id = 'art_saved_csv';
    const fileId = 'renewal-csv-file';
    const title = 'Renewal accounts';
    wire.artifacts.set(id, {
      id, conversation_id: savedChatId, artifact_type: 'saved_file',
      content: { title, file_id: fileId, name: fixture.name, content_type: fixture.mime }, state: {},
    });
    wire.messages.set(savedChatId, [
      { id: 'request-csv', role: 'user', content: 'Export the renewal accounts.' },
      { id: 'response-csv', role: 'assistant', content: `Here is the export. <artifact-marker type="saved_file" id="${id}" title="${title}" stream_status="complete" has_renderable_payload="true" />` },
    ]);
    const reads: Array<string | null> = [];
    const fetch = wire.fetcher;
    wire.fetcher = (input, init) => {
      const url = new URL(input instanceof Request ? input.url : input);
      if (!url.pathname.endsWith(`/attachments/${fileId}/download`)) return fetch(input, init);
      const artifactId = url.searchParams.get('artifact_id');
      reads.push(artifactId);
      if (artifactId !== id) return Promise.resolve(new Response(null, { status: 403 }));
      if (fixture.retry && reads.length === 1) return Promise.resolve(new Response(null, { status: 503 }));
      return Promise.resolve(new Response(fixture.csv, { headers: { 'Content-Type': fixture.mime } }));
    };

    const { close } = await connectLiveChat(context, page, wire);
    try {
      const opener = page.getByRole('button', { name: `Open ${title}`, exact: true });
      await expect(opener).toBeVisible();
      expect(reads).toEqual([]);
      await opener.press('Enter');
      const closeArtifact = page.getByRole('button', { name: 'Close artifact', exact: true });
      const companion = page.locator('acorn-panel').filter({ has: closeArtifact }).filter({ visible: true }).last();
      const downloadButton = companion.getByRole('button', { name: 'Download file', exact: true });
      await expect(downloadButton).toBeEnabled();
      await expect(companion.locator('acorn-inline-alert').filter({ visible: true })).toHaveCount(0);
      const table = companion.getByRole('table');
      await expect(table).toBeVisible({ timeout: 5_000 });
      const headers = table.getByRole('columnheader');
      await expect(headers).toHaveCount(fixture.headers.length);
      for (const [index, label] of fixture.headers.entries()) {
        await expect(headers.nth(index).getByText(label, { exact: true })).toBeVisible();
      }
      const rows = table.getByRole('row').filter({ has: page.getByRole('rowheader') });
      const firstPage = fixture.rows.slice(0, 10);
      await expect(rows).toHaveCount(firstPage.length);
      for (const [index, values] of firstPage.entries()) {
        await expect(cells(rows.nth(index))).toHaveText(values);
      }
      await page.screenshot({ path: info.outputPath('saved-csv-preview.png') });
      if (fixture.rows.length > firstPage.length) {
        const pagination = companion.getByRole('navigation', { name: 'Table pages' });
        await expect(pagination.getByText('Page 1 of 2', { exact: true })).toBeHidden();
        await pagination.getByRole('button', { name: 'Next', exact: true }).press('Enter');
        await expect(rows).toHaveCount(1);
        await expect(cells(rows.first())).toHaveText(fixture.rows[10]);
      }
      const search = companion.getByRole('searchbox');
      await search.fill(fixture.rows[0][1]);
      await expect(rows).toHaveCount(1);
      await expect(cells(rows.first())).toHaveText(fixture.rows[0]);

      const pendingDownload = page.waitForEvent('download');
      await downloadButton.click();
      const download = await pendingDownload;
      expect(download.suggestedFilename()).toBe(fixture.downloadName ?? fixture.name);
      expect(await readFile(await download.path())).toEqual(Buffer.from(fixture.csv));
      expect(reads).toEqual(fixture.retry ? [id, id] : [id]);
      await page.setViewportSize({ width: 390, height: 844 });
      await expect(downloadButton).toBeInViewport();
      await expect(companion.getByRole('button', { name: /^Show all columns/ })).toHaveCount(0);
      await expect(headers).toHaveCount(fixture.headers.length);
      if (fixture.headers.length === 4) {
        const scroll = companion.locator('acorn-table:visible');
        await expect(scroll).toHaveAttribute('data-acorn-table-scroll-fades', /right/);
        await scroll.evaluate(el => { el.scrollLeft = el.scrollWidth; });
        await expect(scroll).toHaveAttribute('data-acorn-table-scroll-fades', /left/);
        await expect(headers.last()).toBeInViewport();
      }
      await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
      await page.screenshot({ path: info.outputPath('saved-csv-preview-narrow.png') });
      await closeArtifact.press('Enter');
      await expect(opener).toBeFocused();
    } finally {
      await close();
    }
  });
}
