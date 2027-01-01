import { expect, test, type Locator } from '@playwright/test';

test.beforeEach(async ({ page }) => {
  await page.route('**/api/runtime-config', async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: 'preview', agentflow: { ...config.agentflow, enabled: false } } });
  });
});

async function expectAbove(upper: Locator, lower: Locator) {
  await expect.poll(async () => {
    const [upperBox, lowerBox] = await Promise.all([upper.boundingBox(), lower.boundingBox()]);
    return upperBox !== null && lowerBox !== null && upperBox.y < lowerBox.y;
  }).toBe(true);
}

const pages = [
    ['/configuration/agents', 'Agents'],
    ['/configuration/skills', 'Skills'],
    ['/configuration/artifacts', 'Artifacts'],
    ['/configuration/mentions', 'Mentions'],
    ['/configuration/guardrails', 'Guardrails'],
    ['/configuration/model-access', 'Model Access'],
    ['/configuration/cost', 'Cost'],
    ['/configuration/usage', 'Usage'],
    ['/configuration/tools', 'Tools'],
    ['/configuration/tools?section=integrations', 'Tools'],
    ['/configuration/tools?section=mcp-servers', 'Tools'],
    ['/context/knowledge-bases', 'Knowledge bases'],
    ['/context/files', 'Files'],
    ['/context/wiki', 'Wiki'],
    ['/lab/experiments', 'Experiments'],
    ['/lab/explorer', 'Explorer'],
    ['/configuration/agents/10000000-0000-4000-8000-000000000002/config', 'Agent Settings'],
    ['/configuration/agents/10000000-0000-4000-8000-000000000002/instructions', 'Instructions'],
    ['/configuration/agents/10000000-0000-4000-8000-000000000002/skills', 'Skills'],
    ['/configuration/agents/10000000-0000-4000-8000-000000000002/artifacts', 'Artifacts'],
    ['/configuration/agents/10000000-0000-4000-8000-000000000002/tools', 'Tools'],
    ['/configuration/agents/10000000-0000-4000-8000-000000000002/knowledge-bases', 'Knowledge Bases'],
    ['/configuration/agents/10000000-0000-4000-8000-000000000002/guardrails', 'Guardrails'],
  ] as const;
for (const width of [1440, 390]) for (const [path, title] of pages) {
  test(`ordinary page title ${title} at ${width}px (${path})`, { tag: width < 1280 ? '@responsive-only' : '@functional' }, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
  await page.goto(path);
  const heading = page.locator('acorn-heading[size="xl"]').getByRole('heading', { name: title, exact: true });
  await expect(heading).toBeVisible();
  await expect(heading).toHaveCount(1);
  expect(await heading.evaluate(node => node.closest('acorn-heading')?.getAttribute('size'))).toBe('xl');
  await expect(heading).toHaveCSS('font-size', '24px');
  await expect(page.getByText(/Organization-wide access|Demo data|Usage preview/)).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  });
}

test('a failed collection read retains its page title', async ({ page }) => {
  await page.route('**/demo/agents.json?*', route => route.fulfill({ status: 503, body: '' }));
  await page.goto('/configuration/agents');
  const content = page.locator('acorn-main-content');
  await expect(content.getByRole('heading', { name: 'Agents', level: 2, exact: true })).toBeVisible();
  await expect(content.getByRole('button', { name: 'Retry', exact: true })).toBeVisible();
});

test('chat retains its specialized header without the ordinary page title', async ({ page }) => {
  await page.goto('/chat/conversations');
  await expect(page.getByRole('heading', { name: 'Chats', exact: true })).toBeVisible();
  await expect(page.locator('acorn-heading[size="xl"]')).toHaveCount(0);
});

test('tabbed reports retain the same title treatment when changing sections', async ({ page }) => {
  await page.goto('/configuration/cost');
  const cost = page.locator('acorn-page-content');
  await expect(cost).toHaveCount(1);
  const costTitle = cost.getByRole('heading', { name: 'Cost', level: 1, exact: true });
  const costTabs = cost.getByRole('tablist', { name: 'Cost sections', exact: true });
  await expect(costTitle).toBeVisible();
  await expect(costTabs).toHaveAttribute('data-acorn-tabs-list', 'grouped');
  await expect(costTabs).toHaveCSS('height', '36px');
  await expectAbove(costTitle, costTabs);
  await page.getByRole('tab', { name: 'Breakdown', exact: true }).click();
  await expect(page.locator('acorn-heading[size="xl"]').getByRole('heading', { name: 'Cost', exact: true })).toBeVisible();
  await page.goto('/configuration/usage');
  await page.getByRole('tab', { name: 'Latency', exact: true }).click();
  await expect(page.locator('acorn-heading[size="xl"]').getByRole('heading', { name: 'Usage', exact: true })).toBeVisible();
});

for (const width of [1440, 390]) test(`Usage keeps its range at the end of the tabs row at ${width}px`, async ({ page }) => {
  await page.setViewportSize({ width, height: 900 });
  await page.goto('/configuration/usage');
  const content = page.locator('acorn-page-content');
  const title = content.getByRole('heading', { name: 'Usage', level: 1, exact: true });
  const range = content.getByRole('combobox', { name: 'Usage range', exact: true });
  const tabs = content.getByRole('tablist', { name: 'Usage sections', exact: true });
  await expect(tabs).not.toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
  await expect(range).toBeVisible();
  await expect(tabs).toHaveCSS('height', '36px');
  await expect(content).toHaveCount(1);
  await expectAbove(title, range);
  const row = content.locator('[data-acorn-tabs-controls]');
  const listBox = (await tabs.boundingBox())!;
  expect((await range.boundingBox())!.height).toBeCloseTo(listBox.height, 0);
  const controlsBox = (await row.boundingBox())!;
  expect(controlsBox.y).toBeCloseTo(listBox.y, 0);
  expect(controlsBox.x).toBeGreaterThanOrEqual(listBox.x + listBox.width);
  const panel = content.getByRole('tabpanel', { name: 'Overview', exact: true });
  expect((await panel.boundingBox())!.y - Math.max(listBox.y + listBox.height, controlsBox.y + controlsBox.height)).toBeCloseTo(48, 0);
  await range.click();
  await page.getByRole('option', { name: 'Last 7 days', exact: true }).click();
  const retained = await range.elementHandle();
  await page.getByRole('tab', { name: 'Latency', exact: true }).click();
  await expect(title).toBeVisible();
  await expect(range).toHaveText('Last 7 days');
  expect(await range.evaluate((node, original) => node === original, retained)).toBe(true);
  await page.getByRole('tab', { name: 'Latency', exact: true }).focus();
  await page.keyboard.press('End');
  await expect(page.getByRole('tab', { name: 'Diagnostics', exact: true })).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(range).toBeFocused();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test('report and settings sections sit below their page title in the heading hierarchy', async ({ page }) => {
  for (const [path, section, titleLevel] of [
    ['/configuration/model-access', 'Model source', 2],
    ['/configuration/cost', 'Budget limits', 1],
    ['/configuration/usage', 'Requests over time', 1],
  ] as const) {
    await page.goto(path);
    if (path === '/configuration/cost') await page.getByRole('tab', { name: 'Budget', exact: true }).click();
    const content = page.locator(titleLevel === 1 ? 'acorn-page-content' : 'acorn-main-content:visible');
    await expect(content.getByRole('heading', { name: section, exact: true, level: titleLevel + 1 })).toBeVisible();
    await expect(content.getByRole('heading', { level: titleLevel })).toHaveCount(1);
    const tabs = content.getByRole('tab');
    for (let index = 1; index < await tabs.count(); index++) {
      await tabs.nth(index).click();
      await expect(content.getByRole('heading', { level: titleLevel })).toHaveCount(1);
      await expect(content.getByRole('heading', { level: titleLevel + 1 }).first()).toBeVisible();
    }
  }
});

test('Agent Context keeps the same section icons when opening Wiki and Files', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/context/brand');
  const navigation = page.getByRole('navigation', { name: 'Area pages', exact: true });
  await expect(navigation.getByRole('link', { name: 'Knowledge Bases', exact: true })).toBeVisible();
  const icons = navigation.locator('[data-acorn-navigation-icon] svg');
  await expect(icons.first()).toBeVisible();
  const initialIcons = await icons.evaluateAll(nodes => nodes.map(node => node.getAttribute('data-app-icon')));
  expect(initialIcons).toHaveLength(await navigation.getByRole('link').count());

  for (const label of ['Wiki', 'Files']) {
    const link = navigation.getByRole('link', { name: label, exact: true });
    await link.click();
    await expect(link).toHaveAttribute('aria-current', 'page');
    await expect(icons).toHaveCount(initialIcons.length);
    expect(await icons.evaluateAll(nodes => nodes.map(node => node.getAttribute('data-app-icon')))).toEqual(initialIcons);
  }

  await page.setViewportSize({ width: 390, height: 844 });
  const openNavigation = page.getByRole('button', { name: 'Open navigation', exact: true });
  await openNavigation.click();
  const mobileNavigation = page.getByRole('navigation', { name: 'Mobile workspace navigation', exact: true });
  const mobileIcons = mobileNavigation.locator('[data-acorn-navigation-icon] svg');
  await expect(mobileIcons).toHaveCount(initialIcons.length);
  expect(await mobileIcons.evaluateAll(nodes => nodes.map(node => node.getAttribute('data-app-icon')))).toEqual(initialIcons);
  await expect(mobileNavigation.getByRole('link', { name: 'Files', exact: true })).toHaveAttribute('aria-current', 'page');
  await mobileNavigation.getByRole('link', { name: 'Wiki', exact: true }).click();
  await expect(page).toHaveURL(/\/context\/wiki/);
  await expect(mobileNavigation).toBeHidden();
});

test('a rejected Tools workspace link keeps the Tools page title', async ({ page }) => {
  await page.goto('/context/files');
  await expect(page.getByRole('heading', { name: 'Files', level: 1, exact: true })).toBeVisible();
  for (const section of ['integrations', 'mcp-servers']) {
    await page.evaluate(section => {
      history.pushState(null, '', `/configuration/tools?section=${section}&provider=demo`);
      dispatchEvent(new PopStateEvent('popstate'));
    }, section);
    await expect(page.getByText('The Tools workspace link is incomplete. Choose an authorized workspace.', { exact: true })).toBeVisible();
    const main = page.getByRole('main', { name: 'Tools', exact: true });
    await expect(main.getByRole('heading', { name: 'Tools', exact: true, level: 1 })).toBeVisible();
  }
});
