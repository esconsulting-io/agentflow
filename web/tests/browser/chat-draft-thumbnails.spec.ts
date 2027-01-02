import { expect, test } from '@playwright/test';
import { sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat } from './chat-live-fixture';
import { openChatAttachmentFileChooser } from './upload-dialogs';
import { samplePdf } from '../fixtures/local-file-preview';

test('draft tiles show image, first PDF page and code previews and open the companion panel', async ({ context, page }) => {
  const wire = sdkChatApi();
  wire.enableAttachments();
  const fetch = wire.fetcher;
  wire.fetcher = (input, init) => {
    if (String(input).endsWith('/attachments/policy')) {
      return Promise.resolve(Response.json({ max_file_size_bytes: 1048576, max_file_count: 3, max_context_tokens_per_file: 4000 }));
    }
    return fetch(input, init);
  };
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const composer = page.locator('acorn-composer');
    const message = composer.getByRole('textbox', { name: 'Message' });
    await message.fill('Review these attachments before rollout.');
    await composer.getByRole('button', { name: 'Add to message' }).click();
    const chooser = await openChatAttachmentFileChooser(page);
    const longPdfName = 'Quarterly rollout readiness brief.pdf';
    await chooser.setFiles([
      { name: 'Readiness.png', mimeType: 'image/png', buffer: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jB9sAAAAASUVORK5CYII=', 'base64') },
      { name: longPdfName, mimeType: 'application/pdf', buffer: samplePdf() },
      { name: 'smoke.py', mimeType: 'application/octet-stream', buffer: Buffer.from('def check_health(client):\n    status = client.get("/health")\n    assert status.ok\n') },
    ]);

    const frame = composer.locator('.acorn-chat-workflow__composer-frame');
    const picker = frame.locator(':scope > acorn-attachment-picker');
    const tiles = picker.locator('[data-acorn-attachment-picker-item]');
    await expect(tiles).toHaveCount(3);
    await expect.poll(async () => {
      const [frameBox, firstTileBox, messageBox] = await Promise.all([
        frame.boundingBox(),
        tiles.first().boundingBox(),
        message.boundingBox(),
      ]);
      if (!frameBox || !firstTileBox || !messageBox) return null;
      return {
        belowFrameTop: firstTileBox.y > frameBox.y,
        aboveMessage: firstTileBox.y + firstTileBox.height <= messageBox.y,
      };
    }).toEqual({ belowFrameTop: true, aboveMessage: true });
    for (const [name, format] of [['Readiness.png', 'image'], [longPdfName, 'pdf'], ['smoke.py', 'code']] as const) {
      const tile = tiles.filter({ hasText: name });
      const thumbnail = tile.locator('[data-acorn-file-image]');
      await expect(thumbnail).toBeVisible();
      await expect(thumbnail).toHaveCSS('height', '88px');
      const icon = tile.locator('.chat-draft-file-icon');
      await expect(icon).toBeVisible();
      await expect(icon.locator('svg')).toHaveAttribute('data-format', format);
      const bounds = (await tile.boundingBox())!;
      const iconBox = (await icon.boundingBox())!;
      const nameBox = (await tile.locator('[data-acorn-file-name]').boundingBox())!;
      expect(iconBox.x).toBeGreaterThan(bounds.x);
      expect(nameBox.x + nameBox.width).toBeLessThan(bounds.x + bounds.width);
      expect(iconBox.x + iconBox.width).toBeLessThan(nameBox.x);
      expect(iconBox.y + iconBox.height / 2).toBeCloseTo(nameBox.y + nameBox.height / 2, 0);
      const inspect = tile.getByRole('button', { name: `Inspect ${name}` });
      await expect(inspect).toBeEnabled();
      const remove = tile.getByRole('button', { name: `Remove ${name}` });
      const removeControl = remove.locator('..');
      await message.hover();
      await expect(removeControl).toHaveCSS('clip-path', 'inset(50%)');
      await expect(thumbnail).toHaveCSS('clip-path', 'none');
      await tile.hover();
      await expect(removeControl).toHaveCSS('clip-path', 'none');
      await expect(thumbnail).toHaveCSS('clip-path', /^polygon\(/);
      const tooltip = tile.getByRole('tooltip');
      if (format === 'pdf') {
        await expect.poll(() => tile.locator('[data-acorn-file-name]').evaluate(el => el.scrollWidth > el.clientWidth)).toBe(true);
        await page.mouse.move(nameBox.x + nameBox.width / 2, nameBox.y + nameBox.height / 2);
        await expect(tooltip).toHaveText(name);
        await message.hover();
        await expect(tooltip).toBeHidden();
        await remove.focus();
        await expect(removeControl).toHaveCSS('clip-path', 'none');
        await page.keyboard.press('Tab');
        await expect(inspect).toBeFocused();
        await expect(removeControl).toHaveCSS('clip-path', 'inset(50%)');
        await expect(tooltip).toHaveText(name);
        await page.keyboard.press('Escape');
        await expect(tooltip).toBeHidden();
      }
      if (name.endsWith('.py')) {
        await inspect.hover();
        await expect(tile.locator('acorn-tooltip > [slot="content"]')).toBeEmpty();
        await expect(tooltip).toBeHidden();
        await inspect.focus();
        await inspect.press('Enter');
      } else {
        const box = (await thumbnail.boundingBox())!;
        await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
      }
      const heading = page.getByRole('heading', { name, exact: true });
      const split = heading.locator('xpath=ancestor::acorn-split-layout[1]');
      const panel = heading.locator('xpath=ancestor::acorn-panel[1]');
      await expect(split).toHaveJSProperty('view', 'split');
      if (name.endsWith('.pdf')) await expect(panel.locator('acorn-document-reader canvas')).toBeVisible();
      else if (name.endsWith('.png')) await expect(panel.getByRole('img', { name })).toBeVisible();
      else await expect(panel.locator('acorn-document-reader pre')).toContainText('def check_health');
      await panel.getByRole('button', { name: 'Close file preview' }).press('Enter');
      await expect(inspect).toBeFocused();
    }
    await expect(page.locator('.chat-pdf-thumbnail-renderer')).toHaveCount(0);
    const codeTile = tiles.filter({ hasText: 'smoke.py' });
    await codeTile.hover();
    await codeTile.getByRole('button', { name: 'Remove smoke.py' }).click();
    await expect(tiles).toHaveCount(2);
  } finally {
    await close();
  }
});

test('keyboard removal keeps focus in the composer', async ({ context, page }) => {
  const wire = sdkChatApi();
  wire.enableAttachments();
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const message = page.getByRole('textbox', { name: 'Message' });
    await message.fill('Review these notes before rollout.');
    await page.getByRole('button', { name: 'Add to message' }).click();
    const chooser = await openChatAttachmentFileChooser(page);
    await chooser.setFiles(['Rollout notes.txt', 'Checklist.txt'].map(name => ({
      name, mimeType: 'text/plain', buffer: Buffer.from('Confirm the rollout owner.'),
    })));

    const firstRemove = page.getByRole('button', { name: 'Remove Rollout notes.txt' });
    const lastRemove = page.getByRole('button', { name: 'Remove Checklist.txt' });
    await expect(firstRemove).toBeEnabled();
    await expect(lastRemove).toBeEnabled();
    await message.focus();
    for (let step = 0; step < 4; step++) await page.keyboard.press('Shift+Tab');
    await expect(firstRemove).toBeFocused();
    await page.keyboard.press('Enter');
    await expect(firstRemove).toHaveCount(0);
    await expect(lastRemove).toBeFocused();
    await page.keyboard.press('Enter');
    await expect(lastRemove).toHaveCount(0);
    await expect(message).toBeFocused();
    await expect(message.locator('..')).toHaveCSS('outline-style', 'none');
    await expect(message).toHaveText('Review these notes before rollout.');
  } finally {
    await close();
  }
});

test('draft previews scroll without pushing Send out of a short viewport', async ({ context, page }) => {
  const wire = sdkChatApi();
  wire.enableAttachments();
  const fetch = wire.fetcher;
  wire.fetcher = (input, init) => {
    const url = new URL(String(input));
    if (url.pathname.endsWith('/attachments/policy')) {
      return Promise.resolve(Response.json({ max_file_size_bytes: 1048576, max_file_count: 6, max_context_tokens_per_file: 4000 }));
    }
    if (url.pathname.endsWith('/attachments') && url.searchParams.get('file_type') === '.csv') {
      return Promise.resolve(Response.json({ detail: 'Fixture listing unavailable' }, { status: 503 }));
    }
    return fetch(input, init);
  };
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const message = page.getByRole('textbox', { name: 'Message' });
    await message.fill('Review these notes before rollout.');
    await page.getByRole('button', { name: 'Add to message' }).click();
    const chooser = await openChatAttachmentFileChooser(page);
    await chooser.setFiles(Array.from({ length: 6 }, (_, index) => ({
      name: `Rollout ${index + 1}.txt`, mimeType: 'text/plain', buffer: Buffer.from('Confirm the rollout owner.'),
    })));

    const list = page.getByRole('list', { name: 'Attachments', exact: true });
    const readyFiles = list.locator('[data-acorn-attachment-picker-item][data-acorn-attachment-picker-quiet]');
    await expect(readyFiles).toHaveCount(6, { timeout: 15_000 });
    const send = page.getByRole('button', { name: 'Send', exact: true });
    await expect(send).toBeEnabled();
    await expect(page.getByText('Couldn’t load saved CSV files.', { exact: true })).toBeVisible();
    await page.setViewportSize({ width: 360, height: 360 });
    await expect(message).toBeInViewport({ ratio: 1 });
    await expect(send).toBeInViewport({ ratio: 1 });
    const lastName = page.locator('[data-acorn-file-name]').filter({ hasText: /^Rollout 6\.txt$/ });
    await expect(lastName).not.toBeInViewport();
    await list.evaluate(element => { element.scrollTop = element.scrollHeight; });
    await expect(lastName).toBeInViewport();
    await expect(send).toBeInViewport({ ratio: 1 });
  } finally {
    await close();
  }
});

test.describe('on touch', () => {
  test.use({ hasTouch: true, isMobile: true, viewport: { width: 390, height: 844 } });

  test('a file can be removed without hovering over its preview', async ({ context, page }) => {
    const wire = sdkChatApi();
    wire.enableAttachments();
    const { close } = await connectLiveChat(context, page, wire);
    try {
      await page.getByRole('button', { name: 'Add to message' }).tap();
      const chooser = await openChatAttachmentFileChooser(page);
      await chooser.setFiles({ name: 'Launch notes.txt', mimeType: 'text/plain', buffer: Buffer.from('Confirm the rollout owner.') });
      const tile = page.locator('[data-acorn-attachment-picker-item]');
      const remove = tile.getByRole('button', { name: 'Remove Launch notes.txt' });
      await expect(remove.locator('..')).toHaveCSS('clip-path', 'none');
      await remove.tap();
      await expect(tile).toHaveCount(0);
    } finally {
      await close();
    }
  });
});
