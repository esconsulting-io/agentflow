import { writeFile } from 'node:fs/promises';
import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { installSkillAuthoring } from '../fixtures/skills/sp09';
import { installSkillAuthoringPersistence } from '../fixtures/skills/sp11';

const panel = (page: Page) => page.locator('acorn-panel[label="Skill draft"]');
async function launch(page: Page) {
  await page.goto('/configuration/skills?query=origin#skills-origin');
  await page.getByRole('button', { name: 'Create', exact: true }).click();
  await page.getByRole('menuitem', { name: 'Create via chat', exact: true }).click();
  await expect(page).toHaveURL(/\/chat\/conversations\?.*prefill=skill-create-via-chat/);
}

test('Skills dirty Close and browser Back retain edits on Keep and restore the native launcher after Discard', async ({ page }) => {
  const api = await installSkillAuthoring(page);
  api.authoringArtifact.persistable = false;
  const errors: string[] = []; page.on('pageerror', error => errors.push(error.message));
  const historyEvents: string[] = [];
  page.on('console', message => {
    if (message.text().startsWith('Skills history:')) historyEvents.push(message.text());
  });
  await page.addInitScript(() => {
    const record = (event: string, delta?: number) => {
      console.debug('Skills history:', JSON.stringify({
        event, path: location.pathname + location.hash, index: history.state?.agentflowWorkspaceIndex, delta,
      }));
    };
    addEventListener('popstate', () => record('popstate'));
    addEventListener('hashchange', () => record('hashchange'));
    addEventListener('beforeunload', () => record('beforeunload'));
    const traverse = history.go.bind(history);
    history.go = delta => {
      record('go', delta);
      return traverse(delta);
    };
    record('document');
  });
  await launch(page); const open = page.getByRole('button', { name: 'Open skill draft', exact: true }); await open.click();
  await expect(panel(page).getByRole('heading', { name: 'Skill draft', exact: true })).toBeFocused();
  const name = panel(page).getByRole('textbox', { name: 'Name (required)', exact: true }); await name.fill('retained-local');
  const close = panel(page).getByRole('button', { name: 'Close skill draft', exact: true });
  await close.click();
  await page.getByRole('alertdialog').getByRole('button', { name: 'Keep editing', exact: true }).click();
  await expect(page.getByRole('alertdialog')).toHaveCount(0);
  await expect(name).toBeEditable();
  await expect(name).toHaveValue('retained-local');
  await name.fill('retained-after-keep');
  await expect(name).toBeFocused();
  await close.click();
  await page.getByRole('alertdialog').getByRole('button', { name: 'Discard changes', exact: true }).click();
  await expect(panel(page)).toHaveCount(0); await expect(open).toBeFocused();
  await open.click(); await name.fill('history-draft');
  await page.evaluate(() => window.history.back());
  await expect(page.getByRole('alertdialog')).toContainText('Unsaved skill changes');
  await page.getByRole('alertdialog').getByRole('button', { name: 'Keep editing', exact: true }).click();
  await expect(page.getByRole('alertdialog')).toHaveCount(0);
  await expect(page).toHaveURL(/\/chat\/conversations/);
  await expect(name).toHaveValue('history-draft');
  await page.evaluate(() => window.history.back());
  try {
    await expect(page.getByRole('alertdialog')).toContainText('Unsaved skill changes');
  } catch (error) {
    const diagnostic = historyEvents.join('\n');
    await writeFile(test.info().outputPath('history-traversal.log'), diagnostic);
    throw new Error(`The second Back did not reopen the Skills draft guard.\n${diagnostic}`, { cause: error });
  }
  await page.getByRole('alertdialog').getByRole('button', { name: 'Discard changes', exact: true }).click();
  await expect(page).toHaveURL(/\/configuration\/skills\?query=origin#skills-origin/);
  expect(api.authoringCalls.filter(call => call.view === 'save')).toEqual([]);
  expect(api.operations).toEqual([]); expect(errors).toEqual([]);
});

test('leaving a pending Skills reset cannot send its prompt after the old reset completes', async ({ page }) => {
  const api = await installSkillAuthoring(page); let release!: () => void;
  api.beforeReset = () => new Promise<void>(resolve => { release = resolve; });
  await launch(page);
  const status = page.getByRole('list', {name: 'Messages in skill design'}).getByRole('status').filter({hasText: 'Starting a new skill conversation…'});
  await expect(status.locator('acorn-loading-indicator')).toBeVisible();
  await expect(page.locator('acorn-composer:visible .acorn-composer-status')).toBeHidden();
  await page.getByRole('navigation', { name: 'Product areas', exact: true }).getByRole('link', { name: 'Agent Configuration', exact: true }).click();
  await page.getByRole('alertdialog').getByRole('button', { name: 'Discard changes', exact: true }).click();
  await expect(page).toHaveURL(/\/configuration\/agents/); release();
  await page.getByRole('navigation', { name: 'Product areas', exact: true }).getByRole('link', { name: 'Chat', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Chats', exact: true })).toBeVisible();
  expect(api.authoringCalls.filter(call => call.view === 'send')).toEqual([]);
  await expect(page.getByRole('button', { name: 'Open skill draft', exact: true })).toHaveCount(0);
});

test('a prefill URL alone cannot create a Skills host or automatic conversation', async ({ page }) => {
  const api = await installSkillAuthoring(page);
  await page.goto('/chat/conversations?prefill=skill-create-via-chat');
  await expect(page.getByRole('heading', { name: 'Chats', exact: true })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Open skill draft', exact: true })).toHaveCount(0);
  expect(api.authoringCalls).toEqual([]);
});

test('confirmed Skills creation retains an unsent Chat draft on Keep and completes return on Discard without replaying writes', async ({ page }) => {
  const api = await installSkillAuthoringPersistence(page);
  await launch(page); await page.getByRole('button', { name: 'Open skill draft', exact: true }).click();
  await expect(panel(page).getByRole('textbox', { name: 'Name (required)', exact: true })).toHaveValue('appointment-planning');
  await page.getByRole('textbox', { name: 'Message', exact: true }).fill('Unsent Chat message');
  await panel(page).getByRole('button', { name: 'Create skill', exact: true }).click();
  await page.getByRole('alertdialog').getByRole('button', { name: 'Keep editing', exact: true }).click();
  await expect(page.getByRole('textbox', { name: 'Message', exact: true })).toHaveText('Unsent Chat message');
  await expect(panel(page).getByRole('button', { name: 'Finish creation', exact: true })).toBeEnabled();
  expect(api.authoringArtifact.state).toMatchObject({ created: true, skill_id: 'skill-C' });
  await panel(page).getByRole('button', { name: 'Finish creation', exact: true }).click();
  await page.getByRole('alertdialog').getByRole('button', { name: 'Discard changes', exact: true }).click();
  await expect(page).toHaveURL(/\/configuration\/skills\?query=origin#skills-origin$/);
  await expect(page.getByRole('button', { name: 'Create', exact: true })).toBeFocused();
  expect(api.operations).toHaveLength(1); expect(api.artifactWrites.filter(call => call.view === 'marker')).toHaveLength(1);
});
