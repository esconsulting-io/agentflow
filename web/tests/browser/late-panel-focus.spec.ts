import { expect, test, type Page } from '@playwright/test';
import { installMentionDetails, mentionPanel, openMention } from './mentions-mn02-fixture';
import { installSkillDetails } from '../fixtures/skills/sp02';
import { clickSettledClose } from './drawer-actions';

async function holdChunk(page: Page, chunk: RegExp) {
  let release!: () => void;
  const held = new Promise<void>(resolve => { release = resolve; });
  await page.route(chunk, async route => {
    const response = await route.fetch();
    if (/ as default\}/.test(await response.text())) await held;
    await route.fulfill({ response });
  });
  return release;
}

test('a late mention details panel leaves focus on the catalog control the user moved to', async ({ page }) => {
  await installMentionDetails(page);
  const release = await holdChunk(page, /MentionDetailsPanel-[^/]*\.js/);
  await page.goto('/configuration/mentions');
  await openMention(page);
  const support = page.getByRole('button', { name: 'View Support case details', exact: true });
  await support.focus();
  release();
  await expect(mentionPanel(page).getByRole('heading', { name: 'Priority', level: 2 })).toBeVisible();
  await expect(support).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(mentionPanel(page).getByRole('heading', { name: 'Support case', level: 2 })).toBeFocused();
  await clickSettledClose(mentionPanel(page).getByRole('button', { name: 'Close mention details', exact: true }));
  await expect(support).toBeFocused();
});

test('a late skill details panel leaves focus on the catalog control the user moved to', async ({ page }) => {
  await installSkillDetails(page);
  const release = await holdChunk(page, /SkillDetailsPanel-[^/]*\.js/);
  await page.goto('/configuration/skills');
  const rows = page.getByRole('table', { name: 'Skills', exact: true }).getByRole('row');
  await rows.filter({ hasText: 'appointment-scheduling' }).getByRole('button', { name: 'Open appointment-scheduling', exact: true }).press('Enter');
  const notes = rows.filter({ hasText: 'meeting-notes' }).getByRole('button', { name: 'Open meeting-notes', exact: true });
  await notes.focus();
  release();
  const panel = page.locator('acorn-panel[label="Skill details"]');
  await expect(panel.getByRole('heading', { name: 'appointment-scheduling', level: 2 })).toBeVisible();
  await expect(notes).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(panel.getByRole('heading', { name: 'meeting-notes', level: 2 })).toBeFocused();
});
