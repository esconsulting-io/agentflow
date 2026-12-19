import { expect, test } from '@playwright/test';

test('every app font weight loads from local assets without the external font service', async ({ page, context }) => {
  const external: string[] = [];
  await context.route(/https:\/\/fonts\.(?:googleapis|gstatic)\.com\//, route => {
    external.push(route.request().url());
    return route.abort('failed');
  });
  await page.route('**/api/runtime-config', async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: 'preview', agentflow: { ...config.agentflow, enabled: false } } });
  });
  await page.goto('/configuration/cost');
  await expect(page.getByRole('heading', { name: 'Cost', exact: true, level: 1 })).toBeVisible();
  const loaded = await page.evaluate(async () => {
    const fonts = ['400 20px Inter', '500 20px Inter', '600 20px Inter', '500 20px "Space Grotesk"'];
    const faces = await Promise.all(fonts.map(font => document.fonts.load(font, 'AgentFlow')));
    await document.fonts.ready;
    return faces.map(list => list.map(face => ({ family: face.family.replaceAll('"', ''), weight: face.weight, status: face.status })));
  });
  expect(loaded).toEqual([
    [{ family: 'Inter', weight: '400', status: 'loaded' }],
    [{ family: 'Inter', weight: '500', status: 'loaded' }],
    [{ family: 'Inter', weight: '600', status: 'loaded' }],
    [{ family: 'Space Grotesk', weight: '500', status: 'loaded' }],
  ]);
  expect(external).toEqual([]);
});
