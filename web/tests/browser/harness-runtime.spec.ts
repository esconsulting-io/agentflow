import { expect, test } from '@playwright/test';

test('the local harness preserves Vue development prop validation', async ({ page }) => {
  const warnings: string[] = [];
  page.on('console', message => { if (message.type() === 'warning') warnings.push(message.text()); });
  await page.route('**/__harness-runtime', route => route.fulfill({ contentType: 'text/html', body: '<div id="probe"></div>' }));
  await page.goto('/__harness-runtime');
  await page.evaluate(async () => {
    const { probeDevelopmentWarnings } = await import('/tests/browser/probes/harness-runtime.ts');
    probeDevelopmentWarnings(document.getElementById('probe')!);
  });
  expect(warnings.some(message => message.includes('Invalid prop: type check failed for prop "count"'))).toBe(true);
});
