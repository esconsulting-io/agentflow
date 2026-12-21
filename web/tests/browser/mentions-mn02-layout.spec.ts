import { expect, test } from '@playwright/test';
import { mentionDeferred, mentionQuery, mentionTable } from './mentions-fixture';
import { installMentionDetails, mentionPanel, openMention } from './mentions-mn02-fixture';
import { clickSettledClose } from './drawer-actions';

test('MN02 renders illustrative families as inline citations with hover previews', async ({ page }) => {
  const api = await installMentionDetails(page), baseline = api.data.mention_types[0];
  const examples = [['account', 'Acme Health'], ['contact', 'Maya Chen'], ['opportunity', 'Acme Health Renewal'], ['meeting', 'Renewal planning sync'], ['email', 'Renewal follow-up and next steps'], ['email_thread', 'Renewal follow-up and next steps'], ['file', 'Renewal Plan.pdf'], ['knowledge_base', 'Renewal playbook'], ['web', 'Agentic workflow benchmarks for GTM teams']];
  for (const [key] of examples) {
    const row = { ...baseline, id: `mt-example-${key}`, key, label: `Example ${key}`, is_system: true, locked: true };
    api.data.mention_types.push(row);
    api.details[row.id] = { ...api.details[baseline.id], ...row, source_config: {}, display_config: {} };
  }
  await page.goto('/configuration/mentions');
  for (const [key, title] of examples) {
    await openMention(page, `Example ${key}`);
    const preview = mentionPanel(page).getByRole('region', { name: 'Mention preview', exact: true });
    const citation = key === 'web'
      ? page.getByRole('link', { name: `${title} (new tab)`, exact: true })
      : page.getByRole('button', { name: title, exact: true });
    await expect(citation).toBeVisible();
    if (key !== 'web') {
      const sourcePreview = page.locator('[data-acorn-source-preview]');
      await citation.hover();
      await expect(sourcePreview).toBeVisible();
      const citationBox = await citation.boundingBox();
      const previewBox = await sourcePreview.boundingBox();
      expect(citationBox).not.toBeNull(); expect(previewBox).not.toBeNull();
      expect(previewBox!.y).toBeGreaterThanOrEqual(citationBox!.y + citationBox!.height);
      if (key === 'knowledge_base') await page.screenshot({ path: test.info().outputPath('mn02-hover-knowledge-base.png') });
      await citation.click();
      await expect(sourcePreview).toBeHidden();
    }
    await expect(preview.locator('article')).toHaveCount(0);
    await clickSettledClose(mentionPanel(page).getByRole('button', { name: 'Close mention details', exact: true }));
    await expect(mentionPanel(page)).toHaveCount(0);
  }
  expect(api.calls.every(call => call.method === 'GET')).toBe(true);
});

test('MN02 dismisses a hover preview before Close and retains settled Escape dismissal', async ({ page }) => {
  await installMentionDetails(page);
  await page.goto('/configuration/mentions'); await openMention(page, 'Account');
  const panel = mentionPanel(page), citation = page.getByRole('button', { name: 'Acme Health', exact: true });
  const sourcePreview = page.locator('[data-acorn-source-preview]');
  await citation.hover(); await expect(sourcePreview).toBeVisible();
  await citation.click(); await expect(sourcePreview).toBeHidden();
  await expect(panel).toBeVisible();
  await clickSettledClose(panel.getByRole('button', { name: 'Close mention details', exact: true }));
  await expect(panel).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'View Account details', exact: true })).toBeFocused();

  await page.setViewportSize({ width: 390, height: 844 }); await openMention(page, 'Account');
  await citation.hover(); await expect(sourcePreview).toBeVisible();
  await page.screenshot({ path: test.info().outputPath('mn02-hover-phone.png') });
  await page.mouse.move(4, 4); await expect(sourcePreview).toBeHidden();
  await expect(panel).toBeVisible();
  await clickSettledClose(panel.getByRole('button', { name: 'Close mention details', exact: true }));
  await expect(panel).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'View Account details', exact: true })).toBeFocused();

  await openMention(page, 'Account'); await expect(panel.getByRole('heading', { name: 'Account', exact: true })).toBeFocused(); await page.keyboard.press('Escape');
  await expect(panel).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'View Account details', exact: true })).toBeFocused();
});

test('MN02 uses the retained root companion across wide, narrow, short, RTL and reduced-motion layouts', async ({ page }) => {
  const api = await installMentionDetails(page), errors: string[] = [], warnings: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('console', message => { if (message.type() === 'warning' && message.text().includes('acorn-')) warnings.push(message.text()); });
  await page.setViewportSize({ width: 1600, height: 1000 });
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.goto('/configuration/mentions');
  const collectionShot = test.info().outputPath('mn02-collection-1600.png');
  await page.screenshot({ path: collectionShot });
  await mentionQuery(page).fill('missing mention');
  await expect(page.getByRole('heading', { name: 'No matching mention types found', exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Clear filters', exact: true })).toBeVisible();
  const noResultsShot = test.info().outputPath('mn02-no-results-1600.png');
  await page.screenshot({ path: noResultsShot });
  await mentionQuery(page).fill('crm'); await openMention(page, 'Support case');
  const split = page.locator('acorn-split-layout.agents-workspace-split');
  await expect(split).toHaveAttribute('view', 'primary');
  await expect(page.locator('table')).toBeAttached();
  expect(Math.abs((await mentionPanel(page).boundingBox())!.y - (await split.boundingBox())!.y)).toBeLessThan(2);
  await expect(mentionPanel(page).locator('acorn-split-layout.drawer-pane-layout')).toHaveAttribute('view', 'primary');
  const desktopDrawerShot = test.info().outputPath('mn02-1600.png');
  await page.screenshot({ path: desktopDrawerShot });
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(split).toHaveAttribute('view', 'primary');
  await expect(mentionPanel(page)).toBeInViewport();
  await expect(mentionPanel(page).getByRole('button', { name: 'Close mention details', exact: true })).toBeInViewport();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  const phoneDrawerShot = test.info().outputPath('mn02-390.png');
  await page.screenshot({ path: phoneDrawerShot });
  await page.setViewportSize({ width: 390, height: 400 });
  const advanced = mentionPanel(page).locator('acorn-disclosure[label="Provider configuration"]');
  await advanced.locator('summary').scrollIntoViewIfNeeded(); await advanced.locator('summary').press('Enter');
  await advanced.getByText('The saved object.', { exact: true }).scrollIntoViewIfNeeded();
  await expect(advanced.getByText('The saved object.', { exact: true })).toBeInViewport();
  await page.evaluate(() => { document.documentElement.dir = 'rtl'; });
  await expect(mentionPanel(page).getByRole('button', { name: 'Close mention details', exact: true })).toBeInViewport();
  await clickSettledClose(mentionPanel(page).getByRole('button', { name: 'Close mention details', exact: true }));
  await expect(mentionPanel(page)).toHaveCount(0);
  await expect(mentionQuery(page)).toHaveValue('crm');
  await expect(page.getByRole('button', { name: 'View Support case details', exact: true })).toBeFocused();
  expect(api.calls.filter(call => call.view === 'mention_types')).toHaveLength(1);
  expect(errors).toEqual([]); expect(warnings).toEqual([]);
});

test('MN02 exposes loading and read-error recovery in the narrow pane and discards closed pending reads', async ({ page }) => {
  const api = await installMentionDetails(page), waiting = mentionDeferred();
  await page.setViewportSize({ width: 390, height: 400 });
  api.beforeDetail = () => waiting.promise;
  try {
    await page.goto('/configuration/mentions'); await openMention(page);
    await expect(mentionPanel(page).getByRole('status')).toContainText('Loading mention details…');
    await expect(mentionPanel(page).getByRole('button', { name: 'Close mention details', exact: true })).toBeInViewport();
    await page.screenshot({ path: test.info().outputPath('mn02-loading-390.png') });
    await page.keyboard.press('Escape'); await expect(mentionPanel(page)).toHaveCount(0);
  } finally { waiting.resolve(); }
  await expect(page.getByRole('button', { name: 'View Priority details', exact: true })).toBeFocused();
  api.beforeDetail = async () => {}; api.detailFailure.set('mt-priority-A', 403); await openMention(page);
  const retry = mentionPanel(page).getByRole('button', { name: 'Try again', exact: true });
  await expect(retry).toBeInViewport();
  await page.screenshot({ path: test.info().outputPath('mn02-error-390.png') });
  api.detailFailure.clear(); await retry.press('Enter');
  await expect(mentionPanel(page)).toContainText('Saved definition for Priority.');
  await expect(mentionPanel(page).getByRole('heading', { name: 'Priority', exact: true })).toBeFocused();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test('MN02 manual preview detail uses the shipped independent saved fixture', async ({ page }) => {
  await installMentionDetails(page); await page.unroute('**/*mentions-preview*.json*');
  await page.goto('/configuration/mentions'); await openMention(page, 'Account');
  await expect(mentionPanel(page)).toContainText('Acme Health');
  await expect(mentionPanel(page).getByRole('region', { name: 'Definition', exact: true })).toContainText('System');
});

test('MN02 retains long saved labels and empty facts without viewport overflow or taking newer outside focus', async ({ page }) => {
  const api = await installMentionDetails(page), longName = 'InternationalCustomerOnboardingAndSupportEscalationReference'.repeat(3);
  api.details['mt-priority-A'].label = longName; api.details['mt-priority-A'].description = '';
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/configuration/mentions'); await openMention(page);
  await expect(mentionPanel(page).getByRole('heading', { name: longName, exact: true })).toBeVisible();
  await expect(mentionPanel(page)).toContainText('No description provided.');
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: test.info().outputPath('mn02-long-390.png') });
  await clickSettledClose(mentionPanel(page).getByRole('button', { name: 'Close mention details', exact: true }));
  await expect(mentionPanel(page)).toHaveCount(0);
  await page.setViewportSize({ width: 1600, height: 1000 }); await openMention(page);
  await clickSettledClose(mentionPanel(page).getByRole('button', { name: 'Close mention details', exact: true }));
  await mentionQuery(page).focus();
  await expect(mentionPanel(page)).toHaveCount(0); await expect(mentionQuery(page)).toBeFocused();
});

test('MN02 centers the inline citation in a 150px preview beside a fixed details rail', async ({ page }) => {
  await installMentionDetails(page);
  await page.setViewportSize({ width: 1600, height: 1000 });
  await page.goto('/configuration/mentions'); await openMention(page, 'Account');
  const panel = mentionPanel(page), layout = panel.locator('[data-drawer-region="split"]'), grid = layout.locator('.drawer-region-grid');
  const preview = panel.locator('.mention-inline-preview');
  await expect(grid).toHaveCSS('grid-template-columns', /\d+px \d+px/);
  const geometry = await preview.evaluate(element => {
    const bounds = element.getBoundingClientRect();
    const citation = element.querySelector('.mention-inline-preview__citation')!.getBoundingClientRect();
    const region = element.closest('[data-drawer-region="split"]')!;
    const main = region.querySelector('.drawer-region-main')!.getBoundingClientRect();
    const rail = region.querySelector('aside')!.getBoundingClientRect();
    return { height: bounds.height, centerX: bounds.x + bounds.width / 2, centerY: bounds.y + bounds.height / 2,
      citationX: citation.x + citation.width / 2, citationY: citation.y + citation.height / 2, mainWidth: main.width, railWidth: rail.width };
  });
  expect(geometry.height).toBe(150);
  expect(Math.abs(geometry.centerX - geometry.citationX)).toBeLessThan(1);
  expect(Math.abs(geometry.centerY - geometry.citationY)).toBeLessThan(1);
  expect(geometry.mainWidth).toBeGreaterThan(geometry.railWidth);
  expect(Math.abs(geometry.railWidth - 320)).toBeLessThan(1);
  const citation = preview.locator('acorn-source-citation');
  const colors = await citation.evaluate(element => {
    const trigger = element.querySelector('button[data-acorn-source-trigger]');
    const badge = element.closest('acorn-badge');
    const sample = document.createElement('span');
    sample.style.color = 'var(--acorn-app-foreground)';
    sample.style.backgroundColor = 'var(--acorn-app-surface-background)';
    document.body.append(sample);
    const expected = getComputedStyle(sample).color;
    const actual = trigger ? getComputedStyle(trigger).color : '';
    const expectedBackground = getComputedStyle(sample).backgroundColor;
    const actualBackground = badge ? getComputedStyle(badge).backgroundColor : '';
    sample.remove();
    return { actual, expected, actualBackground, expectedBackground };
  });
  expect(colors.actual).toBe(colors.expected);
  expect(colors.actualBackground).toBe(colors.expectedBackground);
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(grid).toHaveCSS('grid-template-columns', /^\d+px$/);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test('MN02 opens the Test mention companion and restores focus to its header action', async ({ page }) => {
  const api = await installMentionDetails(page);
  Object.assign(api.data.host, { canSearch: true });
  await page.setViewportSize({ width: 1920, height: 1080 });
  await page.goto('/configuration/mentions'); await openMention(page, 'Priority');
  const panel = mentionPanel(page), action = panel.getByRole('button', { name: 'Open mention search test', exact: true });
  await action.click();
  const layout = panel.locator('acorn-split-layout.drawer-pane-layout'), companion = layout.locator('acorn-panel[label="Mention test"]');
  await expect(layout).toHaveAttribute('view', 'split');
  await expect(companion.getByRole('heading', { name: 'Mention test', exact: true })).toBeFocused();
  await companion.getByRole('button', { name: 'Close mention test', exact: true }).click();
  await expect(layout).toHaveAttribute('view', 'primary');
  await expect(action).toBeFocused();
  await page.setViewportSize({ width: 390, height: 844 });
  await action.click();
  await expect(layout).toHaveAttribute('view', 'companion');
  await expect(companion.getByRole('heading', { name: 'Mention test', exact: true })).toBeFocused();
  await companion.getByRole('button', { name: 'Back to details', exact: true }).click();
  await expect(action).toBeFocused();
});
