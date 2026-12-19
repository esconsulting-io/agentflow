import { expect, type Page } from '@playwright/test';

export async function dismissNativeReload(page: Page) {
  const originalDocument = await page.evaluateHandle(() => document);
  try {
    await Promise.all([
      page.waitForEvent('dialog').then(async dialog => {
        expect(dialog.type()).toBe('beforeunload');
        await dialog.dismiss();
      }),
      page.evaluate(() => window.location.reload()),
    ]);
    expect(await originalDocument.evaluate(original => original === document)).toBe(true);
  } finally {
    await originalDocument.dispose();
  }
}
