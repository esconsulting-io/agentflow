import { responsiveCoverage } from './viewport-lanes';
import { expect, test } from '@playwright/test';

test.beforeEach(async ({ page }) => {
  await page.route('**/api/runtime-config', async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: 'preview', agentflow: { ...config.agentflow, enabled: false } } });
  });
});

for (const [path, heading] of [['/configuration/agents', 'Agents'], ['/configuration/skills', 'Skills']] as const) {
  test(`${heading} uses native constrained geometry inside full-width chrome`, { tag: '@viewport-matrix' }, async ({ page }) => {
    await page.setViewportSize({ width: 2400, height: 1000 });
    await page.goto(path);
    await expect(page.getByRole('heading', { name: heading, exact: true, level: 1 })).toBeVisible();
    const content = page.locator('acorn-main-content');
    await expect(content).toHaveAttribute('variant', 'constrained');
    const wide = await content.evaluate(host => {
      const frame = host.shadowRoot!.querySelector<HTMLElement>('.frame')!;
      return { host: host.getBoundingClientRect().width, frame: frame.getBoundingClientRect().width, padding: parseFloat(getComputedStyle(frame).paddingInlineStart), top: host.getBoundingClientRect().y };
    });
    expect(wide.host).toBeGreaterThan(1536); expect(wide.frame).toBe(1536); expect(wide.padding).toBe(56);
    if (heading === 'Agents') await expect(content.locator('acorn-collection')).toBeVisible();
    const header = page.locator('.agents-inner-work > [slot="surface-header"] acorn-surface-header');
    expect((await header.boundingBox())!.width).toBeGreaterThan(wide.frame);
    expect((await header.boundingBox())!.y).toBeLessThan(wide.top);
    if (responsiveCoverage()) {
      await page.setViewportSize({ width: 390, height: 844 });
      await expect(content).toBeVisible();
      expect(await content.evaluate(host => parseFloat(getComputedStyle(host.shadowRoot!.querySelector('.frame')!).paddingInlineStart))).toBe(16);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    }
  });
}
