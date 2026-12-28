import { readFile } from 'node:fs/promises';
import { expect, test } from '@playwright/test';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat } from './chat-live-fixture';

test.use({ acceptDownloads: true });

test('opens a conversation-scoped Core CSV attachment and downloads its stored bytes', async ({ context, page }, info) => {
  const original = Buffer.from('\uFEFFAccount ID,Company,Notes\r\n001,"Acme, Inc.","Needs ""legal"" review"\r\n002,Globex,Renewal pending\r\n');
  const file = {
    file_id: 'e2331387-5a70-421f-8a54-40869a33b508', original_name: 'renewal-accounts.csv',
    file_type: '.csv', file_size: original.length, estimated_tokens: 0, summary: 'Materialized records_table_csv',
    uploaded_at: '2026-11-29T14:00:00Z', processing_status: 'ready', content_preview_truncated: false,
  };
  const otherId = 'c6ca9377-bbc3-4b8f-91b5-7450304c68ab';
  const wire = sdkChatApi();
  wire.conversations.set(otherId, { ...wire.conversations.get(savedChatId), id: otherId, title: 'Other conversation' });
  wire.messages.set(otherId, [{ id: 'other-answer', role: 'assistant', content: 'This is a separate conversation.' }]);
  const fetch = wire.fetcher;
  const listings: string[] = [];
  let downloads = 0;
  let generated = false;
  let failedListings = 0;
  wire.fetcher = async (input, init) => {
    const url = new URL(input instanceof Request ? input.url : input);
    if (init?.method === 'POST' && url.pathname.endsWith('/chat')) generated = true;
    if (url.pathname.endsWith('/api/v1/attachments')) {
      const conversationId = url.searchParams.get('conversation_id');
      expect(url.searchParams.get('file_type')).toBe('.csv');
      if (conversationId !== savedChatId && conversationId !== otherId) return new Response(null, { status: 403 });
      listings.push(conversationId);
      if (conversationId === savedChatId && generated && failedListings < 2) {
        failedListings++;
        return Response.json({ detail: 'Temporarily unavailable' }, { status: 503 });
      }
      const attachments = conversationId === savedChatId && generated ? [file, {
        ...file, file_id: '13a3e946-a373-44ee-9211-bdad28cd4520', original_name: 'uploaded-notes.csv', summary: 'Uploaded by the user',
      }] : [];
      return Response.json({ attachments, total_count: attachments.length, query_params: {
        agent_id: 'universal', conversation_id: conversationId, file_type: '.csv',
        limit: Number(url.searchParams.get('limit')), offset: Number(url.searchParams.get('offset')),
      } });
    }
    if (url.pathname.endsWith(`/attachments/${file.file_id}/download`)) {
      expect(url.search).toBe('');
      downloads++;
      return new Response(original, { headers: { 'Content-Type': 'text/csv' } });
    }
    return fetch(input, init);
  };

  const { close } = await connectLiveChat(context, page, wire);
  try {
    await expect(page.getByText('My saved answer', { exact: true })).toBeVisible();
    const opener = page.getByRole('button', { name: 'Open renewal-accounts.csv', exact: true });
    await expect.poll(() => listings.includes(savedChatId)).toBe(true);
    await expect(opener).toBeHidden();
    await page.getByRole('textbox', { name: 'Message', exact: true }).fill('Save the renewal accounts as a CSV.');
    await page.getByRole('button', { name: 'Send', exact: true }).click();
    await expect(page.getByText('Hello from Core', { exact: true })).toBeVisible();
    const recovery = page.locator('acorn-inline-alert').filter({ hasText: 'Couldn’t load saved CSV files.' });
    await expect(recovery).toBeVisible();
    await expect(opener).toBeHidden();
    await recovery.getByRole('button', { name: 'Try again', exact: true }).press('Enter');
    await expect(opener).toBeVisible();
    await expect(recovery).toBeHidden();
    await expect(page.getByText('uploaded-notes.csv', { exact: true })).toBeHidden();
    expect(downloads).toBe(0);
    await opener.press('Enter');
    const closePreview = page.getByRole('button', { name: 'Close file preview', exact: true });
    const companion = page.locator('acorn-panel').filter({ has: closePreview }).filter({ visible: true }).last();
    const table = companion.getByRole('table');
    await expect(table).toBeVisible();
    await page.getByRole('button', { name: 'Show all columns for renewal-accounts.csv preview', exact: true }).click();
    const firstRow = table.getByRole('row').filter({ has: page.getByRole('rowheader') }).first();
    await expect(firstRow.getByRole('rowheader').or(firstRow.getByRole('cell'))).toHaveText(['001', 'Acme, Inc.', 'Needs "legal" review']);
    await page.screenshot({ path: info.outputPath('core-saved-csv-preview.png') });
    const pendingDownload = page.waitForEvent('download');
    await companion.getByRole('button', { name: 'Download file', exact: true }).click();
    const download = await pendingDownload;
    expect(download.suggestedFilename()).toBe(file.original_name);
    expect(await readFile(await download.path())).toEqual(original);
    expect(downloads).toBe(1);
    await closePreview.press('Enter');
    await expect(opener).toBeFocused();

    await page.getByRole('button', { name: 'Other conversation', exact: true }).click();
    await expect(page.getByText('This is a separate conversation.', { exact: true })).toBeVisible();
    await expect.poll(() => listings.includes(otherId)).toBe(true);
    await expect(opener).toBeHidden();
    await page.getByRole('button', { name: 'Saved conversation', exact: true }).click();
    await expect(opener).toBeVisible();
  } finally {
    await close();
  }
});
