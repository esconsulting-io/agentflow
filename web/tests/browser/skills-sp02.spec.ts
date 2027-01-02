import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { installSkillDetails, playbook } from '../fixtures/skills/sp02';
import { clickSettledClose } from './drawer-actions';

const row = (page: Page, name = 'appointment-scheduling') => page.getByRole('table', { name: 'Skills', exact: true }).getByRole('row').filter({ hasText: name });
const panel = (page: Page) => page.locator('acorn-panel[label="Skill details"]');
async function openSkill(page: Page, name = 'appointment-scheduling') {
  await row(page, name).getByRole('button',{name:`Open ${name}`,exact:true}).click();
  await expect(panel(page)).toBeVisible();
  await expect(page.getByRole('region', { name: 'Skill details', exact: true })).toHaveCount(1);
}
const openFiles = (page: Page) => panel(page).getByRole('tab', { name: /^Files/ }).click();
const files = (page: Page) => panel(page).getByRole('tree', { name: 'Skill files', exact: true });
const preview = (page: Page) => panel(page).locator('.skill-file-reader');

test('local/skill.detail.open', async ({ page }) => {
  const api = await installSkillDetails(page); await page.goto('/configuration/skills');
  await row(page).press('Enter');
  await expect(panel(page)).toBeVisible();
  await expect(row(page)).toHaveAttribute('aria-selected', 'true');
  await expect.poll(() => api.detailReads).toEqual([{ id: 'skill-A', includeDisabled: true }]);
  await clickSettledClose(page.getByRole('button', { name: 'Close skill details', exact: true }));
  await row(page, 'meeting-notes').press('Space');
  await expect(panel(page).getByRole('heading', { name: 'meeting-notes', exact: true })).toBeVisible();
  await clickSettledClose(page.getByRole('button', { name: 'Close skill details', exact: true }));
  await expect(panel(page)).toHaveCount(0);
  await row(page).getByRole('cell', { name: 'User', exact: true }).click();
  await expect(panel(page).getByRole('heading', { name: 'appointment-scheduling', exact: true, level: 2 })).toBeVisible();
  expect(api.writes).toEqual([]);
});

test('local/skill.detail.read', async ({ page }) => {
  await installSkillDetails(page); await page.goto('/configuration/skills'); await openSkill(page);
  await expect(panel(page).getByText('Saved appointment guidance.', { exact: true })).toBeVisible();
  await expect(panel(page).getByText('Department override', { exact: true })).toBeVisible();
  await expect(panel(page).getByText('scheduling', { exact: true })).toBeVisible();
  await expect(panel(page).getByRole('tab', { name: 'Overview', exact: true })).toHaveAttribute('aria-selected', 'true');
  const playbookItem = panel(page).getByRole('region', { name: 'Skill playbook', exact: true }).locator('acorn-item');
  const summary = playbookItem.locator('summary');
  const rendered = playbookItem.getByRole('region', { name: 'SKILL.md: rendered' });
  const playbookHeading = rendered.getByRole('heading', { name: 'Appointment playbook', exact: true });
  await summary.scrollIntoViewIfNeeded();
  const restingFill = await summary.evaluate(item => getComputedStyle(item).backgroundColor);
  const edge = await summary.boundingBox();
  const itemEdge = await playbookItem.boundingBox();
  expect(edge!.x - itemEdge!.x).toBeLessThanOrEqual(1);
  expect(edge!.y - itemEdge!.y).toBeLessThanOrEqual(1);
  expect(itemEdge!.x + itemEdge!.width - edge!.x - edge!.width).toBeLessThanOrEqual(1);
  await page.mouse.move(itemEdge!.x + 2, itemEdge!.y + itemEdge!.height / 2);
  await expect(summary).not.toHaveCSS('background-color', restingFill);
  await expect(playbookHeading).toBeHidden();
  const hoverFill = await summary.evaluate(item => getComputedStyle(item).backgroundColor);
  await page.mouse.down();
  await expect(summary).not.toHaveCSS('background-color', hoverFill);
  await page.mouse.up();
  await expect(playbookHeading).toBeVisible();
  await page.mouse.move(0, 0);
  await summary.press('Space');
  await expect(playbookHeading).toBeHidden();
  await summary.press('Enter');
  await expect(playbookHeading).toBeVisible();
  await expect(playbookItem.locator('[data-acorn-content-preview-title]')).toBeHidden();
  await playbookItem.getByRole('radio', { name: 'Source', exact: true }).click();
  await expect(playbookItem.getByRole('region', { name: 'SKILL.md: source' }).locator('code')).toContainText('Use the scheduling tool.');
  await playbookItem.getByRole('radio', { name: 'Rendered', exact: true }).click();
  await summary.press('Space');
  await expect(playbookHeading).toBeHidden();
  await expect(summary).toBeFocused();
  await expect(summary).toHaveCSS('outline-style', 'none');
  await expect(summary).not.toHaveCSS('background-color', restingFill);
  await openFiles(page);
  await expect(preview(page).getByRole('region', { name: 'SKILL.md: rendered' }).getByRole('paragraph')).toBeVisible();
  await expect(files(page)).toBeVisible();
  await row(page, 'system-planning').getByRole('button', { name: 'Open system-planning', exact: true }).press('Enter');
  await expect(panel(page).getByText('System', { exact: true })).toBeVisible();
  await openFiles(page);
  await expect(files(page).getByRole('treeitem', { name: 'SKILL.md', exact: true })).toBeVisible();
});

test('local/skill.detail.stacked-information', async ({ page }) => {
  const api = await installSkillDetails(page);
  api.details.get('skill-A')!.tags = ['Scheduling', 'Calendar coordination', 'Appointment reminders'];
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto('/configuration/skills');
  await openSkill(page);

  const information = panel(page).locator('acorn-information-list');
  await expect(information).toHaveCount(1);
  await expect(information).toHaveAttribute('layout', 'stacked');
  const terms = information.locator('dt');
  await expect(terms).toHaveText(['Status', 'Source', 'Scope', 'Tags', 'Version']);
  const tags = information.getByRole('list').getByRole('listitem');
  await expect(tags).toHaveText(['Scheduling', 'Calendar coordination', 'Appointment reminders']);

  await expect(panel(page).getByText('Saved appointment guidance.', { exact: true })).toBeVisible();
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 900 });
    const fieldsAreStacked = await terms.evaluateAll(labels => labels.every(label => {
      const term = label.getBoundingClientRect();
      const value = label.nextElementSibling!.getBoundingClientRect();
      return Math.abs(value.left - term.left) < 1 && value.top >= term.bottom;
    }));
    expect(fieldsAreStacked).toBe(true);
  }
  expect(await tags.last().evaluate(tag => tag.getBoundingClientRect().top >
    tag.parentElement!.firstElementChild!.getBoundingClientRect().top)).toBe(true);
});

test('local/skill.detail.loading', async ({ page }) => {
  const api = await installSkillDetails(page); let release!: () => void;
  api.beforeDetail = () => new Promise<void>(resolve => { release = resolve; });
  await page.goto('/configuration/skills'); await openSkill(page);
  await expect(panel(page).getByRole('heading', { name: 'appointment-scheduling', exact: true })).toBeVisible();
  await expect(panel(page).getByRole('status')).toContainText('Loading skill');
  await expect(panel(page).getByRole('button', { name: 'Edit', exact: true })).toHaveCount(0);
  release();
  await expect(panel(page).getByText('Saved appointment guidance.', { exact: true })).toBeVisible();
});

test('local/skill.detail.error', async ({ page }) => {
  const api = await installSkillDetails(page); api.detailErrors.add('skill-A');
  await page.goto('/configuration/skills'); await openSkill(page);
  await expect(panel(page).getByRole('alert')).toContainText('Couldn’t load skill details.');
  await expect(panel(page).getByRole('button', { name: 'Retry loading skill', exact: true })).toBeVisible();
  await expect(panel(page).getByRole('button', { name: 'Edit', exact: true })).toHaveCount(0);
});

test('local/skill.detail.retry', async ({ page }) => {
  const api = await installSkillDetails(page); api.detailErrors.add('skill-A');
  await page.goto('/configuration/skills'); await openSkill(page);
  await panel(page).getByRole('button', { name: 'Retry loading skill', exact: true }).click();
  await expect.poll(() => api.detailReads.length).toBe(2);
  await expect(panel(page).getByRole('alert')).toBeVisible();
  api.detailErrors.clear();
  await panel(page).getByRole('button', { name: 'Retry loading skill', exact: true }).click();
  await expect(panel(page).getByText('Saved appointment guidance.', { exact: true })).toBeVisible();
  expect(api.detailReads.every(read => read.id === 'skill-A')).toBe(true);
});

test('local/skill.detail.close', async ({ page }) => {
  const api = await installSkillDetails(page); await page.goto('/configuration/skills');
  await page.getByRole('searchbox', { name: 'Search skills', exact: true }).fill('appointment');
  await openSkill(page);
  await clickSettledClose(page.getByRole('button', { name: 'Close skill details', exact: true }));
  await expect(panel(page)).toHaveCount(0);
  await expect(page.getByRole('searchbox', { name: 'Search skills', exact: true })).toHaveValue('appointment');
  await expect(page.getByRole('button', { name: 'Open appointment-scheduling', exact: true })).toBeFocused();
  expect(api.writes).toEqual([]);
});

test('local/skill.detail.switch', async ({ page }) => {
  const api = await installSkillDetails(page); let release!: () => void;
  api.beforeDetail = id => id === 'skill-A' ? new Promise<void>(resolve => { release = resolve; }) : Promise.resolve();
  await page.goto('/configuration/skills'); await openSkill(page);
  await row(page, 'meeting-notes').getByRole('button', { name: 'Open meeting-notes', exact: true }).press('Enter');
  await expect(panel(page).getByText('Summarize meetings', { exact: true })).toBeVisible();
  release(); await expect.poll(() => api.detailCompleted.includes('skill-A')).toBe(true);
  await expect(panel(page).getByRole('heading', { name: 'meeting-notes', exact: true })).toBeVisible();
  await expect(panel(page).getByText('Saved appointment guidance.', { exact: true })).toHaveCount(0);
});

test('local/skill.detail.playbook.view', async ({ page }) => {
  const api = await installSkillDetails(page);
  api.details.get('skill-A')!.body = playbook + '\n\n## Preparation\n\n- Confirm the time zone.';
  await page.goto('/configuration/skills'); await openSkill(page);
  const applicationText = panel(page).getByText('Saved appointment guidance.', { exact: true });
  const fontFamily = await applicationText.evaluate(node => getComputedStyle(node).fontFamily);
  await openFiles(page);
  const playbookView = preview(page);
  await expect(playbookView.locator('[data-acorn-content-preview-title]')).toHaveText('SKILL.md');
  await playbookView.getByRole('radio', { name: 'Source', exact: true }).click();
  await expect(playbookView.getByRole('region', { name: 'SKILL.md: source' }).locator('code')).toContainText('Appointment playbook');
  await playbookView.getByRole('radio', { name: 'Rendered', exact: true }).click();
  await expect(playbookView.getByRole('heading', { name: 'Appointment playbook', exact: true })).toBeVisible();
  const listItem = playbookView.getByRole('listitem').filter({ hasText: 'Confirm the time zone.' });
  await expect(listItem).toHaveCSS('font-family', fontFamily);
  const bodyStyle = await playbookView.locator('acorn-markdown').evaluate(node => {
    const style = getComputedStyle(node);
    return { fontSize: style.fontSize, lineHeight: style.lineHeight };
  });
  await expect(listItem).toHaveCSS('font-size', bodyStyle.fontSize);
  await expect(listItem).toHaveCSS('line-height', bodyStyle.lineHeight);
  const preparation = playbookView.getByRole('heading', { name: 'Preparation', exact: true, level: 4 });
  await expect(preparation).toBeVisible();
  expect(Number(await preparation.evaluate(node => getComputedStyle(node).fontWeight))).toBeGreaterThan(400);
  expect(api.writes).toEqual([]);
});

test('local/skill.detail.file.header stays available while reading and reveals a truncated filename', async ({ page }) => {
  const api = await installSkillDetails(page);
  const filename = 'appointment-scheduling-guidance-for-new-patients-and-external-clinics.md';
  const path = `references/${filename}`;
  const content = '# Scheduling guide\n\n' + Array.from({ length: 48 }, () =>
    'Confirm the appointment type and offer a time in the patient’s local time zone.').join('\n\n');
  api.details.get('skill-A')!.files.push({ path, size: content.length });
  api.files.set(`skill-A:${path}`, content);
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.goto('/configuration/skills');
  await openSkill(page);
  await openFiles(page);
  const row = files(page).getByRole('treeitem', { name: filename, exact: true });
  const listLabel = row.locator('.skill-filename');
  const extensionFits = (label: Element) => {
    const [stem, extension] = Array.from(label.children) as HTMLElement[];
    const labelBox = label.getBoundingClientRect(), extensionBox = extension.getBoundingClientRect();
    return stem.scrollWidth > stem.clientWidth && extensionBox.width > 0 &&
      extensionBox.left >= labelBox.left - 1 && extensionBox.right <= labelBox.right + 1;
  };
  await expect(listLabel.locator('bdi').last()).toHaveText('.md');
  expect(await listLabel.evaluate(extensionFits)).toBe(true);
  await row.click();

  const filePreview = preview(page);
  const toolbar = filePreview.locator('[data-acorn-content-preview-toolbar]');
  const fileTitle = toolbar.locator('[data-acorn-content-preview-title]');
  const reader = filePreview.getByRole('region', { name: `${path}: rendered`, exact: true });
  const heading = reader.getByRole('heading', { name: 'Scheduling guide' });
  await expect(toolbar.getByRole('button', { name: 'Copy', exact: true })).toBeVisible();
  await expect(heading).toBeVisible();
  await expect.poll(async () => {
    const [titleBox, headingBox] = await Promise.all([fileTitle.boundingBox(), heading.boundingBox()]);
    return titleBox && headingBox ? Math.abs(titleBox.x - headingBox.x) : null;
  }).toBe(0);
  const rowPosition = (await toolbar.boundingBox())!;
  expect(await reader.evaluate(node => { node.scrollTop = 160; return node.scrollTop; })).toBeGreaterThan(0);
  expect(await toolbar.boundingBox()).toEqual({ ...rowPosition, y: expect.closeTo(rowPosition.y, 0) });

  await page.setViewportSize({ width: 390, height: 844 });
  const reveal = toolbar.getByRole('button', { name: `Show full filename: ${path}`, exact: true });
  const previewLabel = reveal.locator('[data-acorn-filename-label]');
  await expect(previewLabel.locator('[data-acorn-filename-extension]')).toHaveText('.md');
  expect(await previewLabel.evaluate(extensionFits)).toBe(true);
  await reveal.press('Enter');
  const fullFilename = page.getByRole('dialog', { name: 'Full filename', exact: true });
  await expect(fullFilename).toHaveText(path);
  await fullFilename.press('Escape');
  await expect(fullFilename).toBeHidden();
  await expect(reveal).toBeFocused();
  await expect(toolbar.getByRole('radio', { name: 'Rendered', exact: true })).toBeChecked();
  await expect(toolbar.getByRole('radio', { name: 'Source', exact: true })).toBeVisible();
  await expect(toolbar.getByRole('button', { name: 'Copy', exact: true })).toBeVisible();
  expect(api.writes).toEqual([]);
});

test('local/skill.detail.copy', async ({ page }) => {
  await installSkillDetails(page);
  await page.addInitScript(() => {
    Object.assign(window, { skillClipboardWrites: [] as string[], rejectSkillClipboard: false });
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: async (text: string) => {
      if (Reflect.get(window, 'rejectSkillClipboard')) throw new Error('Synthetic clipboard rejection');
      (Reflect.get(window, 'skillClipboardWrites') as string[]).push(text);
    } } });
  });
  await page.goto('/configuration/skills'); await openSkill(page);
  await openFiles(page);
  const copy = preview(page).getByRole('button', { name: 'Copy', exact: true });
  await copy.click();
  await expect(copy).toHaveAttribute('title', 'Copied');
  await expect(preview(page).getByRole('status')).toHaveCSS('clip-path', 'inset(50%)');
  expect(await page.evaluate(() => Reflect.get(window, 'skillClipboardWrites'))).toEqual([playbook]);
  await expect(copy).toBeVisible();
  await page.evaluate(() => Reflect.set(window, 'rejectSkillClipboard', true));
  await copy.click();
  await expect(preview(page).getByRole('status')).toContainText('Could not copy.');
  await expect(copy).toBeVisible();
  expect(await page.evaluate(() => Reflect.get(window, 'skillClipboardWrites'))).toEqual([playbook]);
});

test('local/skill.detail.files.navigate', async ({ page }) => {
  await installSkillDetails(page); await page.goto('/configuration/skills'); await openSkill(page);
  await openFiles(page);
  const tree = files(page);
  const playbookItem = tree.getByRole('treeitem', { name: 'SKILL.md', exact: true });
  const guideItem = tree.getByRole('treeitem', { name: 'guide.md', exact: true });
  const scriptItem = tree.getByRole('treeitem', { name: 'check.py', exact: true });
  await expect(playbookItem).toHaveAttribute('aria-selected', 'true');
  await expect(playbookItem).not.toBeFocused();
  const selectedFill = await playbookItem.evaluate(row => getComputedStyle(row).backgroundColor);
  const unselectedFill = await guideItem.evaluate(row => getComputedStyle(row).backgroundColor);
  expect(selectedFill).not.toBe(unselectedFill);

  await tree.focus(); await page.keyboard.press('Home');
  await expect(playbookItem).toBeFocused();
  await page.keyboard.press('ArrowDown');
  await page.keyboard.press('ArrowLeft');
  await expect(tree.getByRole('treeitem', { name: 'references', exact: true })).toHaveAttribute('aria-expanded', 'false');
  await page.keyboard.press('ArrowRight'); await page.keyboard.press('ArrowDown'); await page.keyboard.press('Enter');
  await expect(preview(page).getByRole('heading', { name: 'Guide', exact: true })).toBeVisible();
  await page.keyboard.press('End');
  await expect(scriptItem).toBeFocused();
  await expect(guideItem).toHaveAttribute('aria-selected', 'true');
  await expect(guideItem).toHaveCSS('background-color', selectedFill);
  expect(await guideItem.evaluate(item => {
    const button = item.getBoundingClientRect(), row = item.closest('li')!.getBoundingClientRect();
    return button.left === row.left && button.right === row.right;
  })).toBe(true);
  await expect(playbookItem).toHaveCSS('background-color', unselectedFill);
  await page.keyboard.press('Space');
  await expect(preview(page)).toContainText('print("ready")');
  await expect(scriptItem).toHaveAttribute('aria-selected', 'true');
  await expect(guideItem).toHaveCSS('background-color', unselectedFill);
});

test('local/skill.detail.file.read', async ({ page }) => {
  const api = await installSkillDetails(page); let release!: () => void;
  api.beforeFile = () => new Promise<void>(resolve => { release = resolve; });
  await page.goto('/configuration/skills'); await openSkill(page);
  await openFiles(page);
  await files(page).getByRole('treeitem', { name: 'guide.md', exact: true }).click();
  await expect(preview(page).getByRole('status')).toContainText('Loading file'); release();
  await expect(preview(page).getByRole('heading', { name: 'Guide', exact: true })).toBeVisible();
  await preview(page).getByRole('radio', { name: 'Source', exact: true }).click();
  await expect(preview(page).getByRole('region', { name: 'references/guide.md: source' }).locator('code')).toContainText('# Guide');
  expect(api.writes).toEqual([]);
});

test('local/skill.detail.file.error', async ({ page }) => {
  const api = await installSkillDetails(page); api.fileErrors.add('skill-A:references/guide.md');
  await page.goto('/configuration/skills'); await openSkill(page);
  await openFiles(page);
  await files(page).getByRole('treeitem', { name: 'guide.md', exact: true }).click();
  await expect(preview(page).getByRole('alert')).toContainText('Couldn’t load references/guide.md.');
  api.fileErrors.clear();
  await preview(page).getByRole('button', { name: 'Retry loading file', exact: true }).click();
  await expect(preview(page).getByRole('heading', { name: 'Guide', exact: true })).toBeVisible();
  await files(page).getByRole('treeitem', { name: 'check.py', exact: true }).click();
  await expect(preview(page)).toContainText('print("ready")');
  await files(page).getByRole('treeitem', { name: 'guide.md', exact: true }).click();
  await expect(preview(page).getByRole('heading', { name: 'Guide', exact: true })).toBeVisible();
});

test('local/skill.detail.file.stale', async ({ page }) => {
  const api = await installSkillDetails(page); let release!: () => void;
  api.beforeFile = key => key.endsWith('guide.md') ? new Promise<void>(resolve => { release = resolve; }) : Promise.resolve();
  await page.goto('/configuration/skills'); await openSkill(page);
  await openFiles(page);
  await files(page).getByRole('treeitem', { name: 'guide.md', exact: true }).click();
  await expect.poll(() => api.fileReads.length).toBe(1);
  await files(page).getByRole('treeitem', { name: 'check.py', exact: true }).click();
  await expect(preview(page)).toContainText('print("ready")');
  release(); await expect.poll(() => api.fileCompleted.includes('skill-A:references/guide.md')).toBe(true);
  await expect(preview(page).locator('[data-acorn-content-preview-title]')).toHaveText('scripts/check.py');
  await expect(preview(page).getByRole('radio', { name: 'Source', exact: true })).toHaveCount(0);
  await expect(preview(page).getByRole('button', { name: 'Copy', exact: true })).toBeVisible();
  await expect(preview(page).getByRole('heading', { name: 'Guide', exact: true })).toHaveCount(0);
});

test('SP02 renders the root companion and restores focus across wide, narrow and RTL layouts', async ({ page }, info) => {
  const api = await installSkillDetails(page);
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.goto('/configuration/skills'); await openSkill(page);
  await expect(panel(page).getByRole('heading', { name: 'appointment-scheduling', exact: true })).toBeFocused();
  await openFiles(page);
  await files(page).getByRole('treeitem', { name: 'check.py', exact: true }).click();
  await expect(preview(page)).toContainText('print("ready")');
  await page.screenshot({ path: info.outputPath('skills-sp02-wide.png') });
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.getByRole('table', { name: 'Skills', exact: true })).toBeHidden();
  await preview(page).locator('[data-acorn-content-preview-title]').filter({ hasText: 'check.py' }).scrollIntoViewIfNeeded();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath('skills-sp02-narrow.png') });
  const back = panel(page).getByRole('button', { name: 'Back to files', exact: true });
  const script = files(page).getByRole('treeitem', { name: 'check.py', exact: true });
  await expect(files(page)).toBeHidden();
  await back.click();
  await expect(script).toBeFocused();
  await expect(script).toHaveAttribute('aria-selected', 'true');
  await script.press('Enter');
  await expect(back).toBeFocused();
  await expect(preview(page)).toContainText('print("ready")');
  await clickSettledClose(panel(page).getByRole('button', { name: 'Close skill details', exact: true }));
  await expect(page.getByRole('button', { name: 'Open appointment-scheduling', exact: true })).toBeFocused();
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.evaluate(() => document.documentElement.dir = 'rtl');
  await openSkill(page);
  await expect(panel(page).getByRole('heading', { name: 'appointment-scheduling', exact: true })).toBeFocused();
  await openFiles(page);
  await expect(files(page)).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath('skills-sp02-rtl.png') });
  await clickSettledClose(panel(page).getByRole('button', { name: 'Close skill details', exact: true }));
  await expect(page.getByRole('button', { name: 'Open appointment-scheduling', exact: true })).toBeFocused();
  expect(api.writes).toEqual([]);
});

test('SP02 close preserves newer outside focus and falls back when the selected row is filtered out', async ({page}) => {
  const api=await installSkillDetails(page);await page.setViewportSize({width:1440,height:1000});
  await page.goto('/configuration/skills');await openSkill(page);
  const search=page.getByRole('searchbox',{name:'Search skills',exact:true});
  await clickSettledClose(panel(page).getByRole('button',{name:'Close skill details',exact:true}));
  await search.focus();await expect(panel(page)).toHaveCount(0);await expect(search).toBeFocused();
  await openSkill(page);await search.fill('meeting');
  await clickSettledClose(panel(page).getByRole('button',{name:'Close skill details',exact:true}));
  await expect(panel(page)).toHaveCount(0);
  await expect(page.getByRole('heading',{name:'Skills',exact:true, level: 1})).toBeFocused();
  await expect(search).toHaveValue('meeting');expect(api.writes).toEqual([]);
});
