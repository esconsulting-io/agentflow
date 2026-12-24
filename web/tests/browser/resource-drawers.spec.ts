import { expect, test } from '@playwright/test';
import type { Locator, Page } from '@playwright/test';
import { installSkillDetails } from '../fixtures/skills/sp02';
import { installArtifacts } from './artifacts-fixture';
import { editGuardrail, guardrailPanel, installGuardrails, openGuardrail, openGuardrails } from './guardrails-fixture';
import { installKnowledgeBases } from './knowledge-bases-fixture';
import { installMentionDetails } from './mentions-mn02-fixture';
import { editMention, installMentionEditor, mentionEditor } from './mentions-mn03-fixture';
import { edit, installSettings, panel as toolPanel } from './tools-settings-fixture';
import { installMcpSettings, openMcpSettings } from './mcp-settings-fixture';
import { installIntegrationSettings, revealIntegration } from './integration-settings-fixture';
import { catalog as mcpCatalog, installMcpCatalog, openMcpCatalog } from './mcp-catalog-fixture';
import { clickSettledClose } from './drawer-actions';


const backdrop = (page: Page) => page.locator('.agents-resource-drawer-backdrop');
const companion = (page: Page) => page.locator('.agents-workspace-companion');

const toolsEditors = [
  { catalog: 'MCPs', path: '/configuration/tools?section=mcp-servers', launcher: 'Manage Static connector',
    panel: 'MCP settings', heading: 'Static connector', field: 'Display name (required)', install: installMcpSettings, expand: openMcpSettings },
  { catalog: 'Integrations', path: '/configuration/tools?section=integrations', launcher: 'View Inventory API',
    panel: 'Integration settings', heading: 'Inventory API', field: 'Name (required)', install: installIntegrationSettings, expand: revealIntegration },
] as const;

const catalogs = [
  ['Artifacts', '/configuration/artifacts', 'View Quarterly brief details', 'Artifact type details', installArtifacts],
  ['Skills', '/configuration/skills', 'Open appointment-scheduling', 'Skill details', installSkillDetails],
  ['Guardrails', '/configuration/guardrails', 'PII detection', 'Guardrail details', installGuardrails],
  ['Mentions', '/configuration/mentions', 'View Priority details', 'Mention type details', installMentionDetails],
  ...toolsEditors.map(({ catalog, path, launcher, panel, install }) => [catalog, path, launcher, panel, install] as const),
] as const;

for (const [catalog, path, launcherLabel, panelLabel, install] of catalogs) {
  test(`${catalog} opens over the retained catalog and closes on an outside click`, async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await install(page);
    await page.goto(path);
    const launcher = page.getByRole('button', { name: launcherLabel, exact: true });
    await expect(launcher).toBeVisible({ timeout: 12000 });
    const catalogPage = page.locator('.agents-main');
    const layout = page.locator('.agents-layout');
    const initial = (await catalogPage.boundingBox())!;
    await expect(backdrop(page)).toHaveCount(0);

    await launcher.press('Enter');
    const drawer = companion(page);
    const panel = drawer.getByRole('region', { name: panelLabel, exact: true });
    await expect(panel).toBeVisible();
    await expect(drawer).not.toHaveCSS('box-shadow', 'none');
    await expect(drawer).toHaveCSS('transform', 'none');
    expect(await backdrop(page).boundingBox()).toEqual(await layout.boundingBox());
    expect(await catalogPage.boundingBox()).toEqual(initial);
    const bounds = (await drawer.boundingBox())!;
    expect(bounds.x).toBeGreaterThan(initial.x);
    expect(bounds.x + bounds.width).toBeCloseTo(initial.x + initial.width);
    expect(bounds.y).toBeCloseTo(initial.y);
    expect(await drawer.evaluate(element => {
      const { x, y, width } = element.getBoundingClientRect();
      return element.contains(document.elementFromPoint(x + width / 2, y + 10));
    })).toBe(true);

    await backdrop(page).click({ position: { x: 24, y: 104 } });
    await expect(panel).toHaveCount(0);
    await expect(backdrop(page)).toHaveCount(0);
    await expect(launcher).toBeFocused();
    await expect(page).toHaveURL(new URL(path, page.url()).toString());
    expect(await catalogPage.boundingBox()).toEqual(initial);
  });
}

test('Knowledge Bases opens a modal drawer and restores the filtered catalog', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await installKnowledgeBases(page);
  await page.goto('/context/knowledge-bases');
  const search = page.getByRole('searchbox', { name: 'Search knowledge bases', exact: true });
  await search.fill('Alpha');
  const launcher = page.getByRole('button', { name: 'Open Alpha handbook', exact: true });
  const drawer = page.locator('acorn-drawer[open] [data-collection-detail="Knowledge base details"]');
  await launcher.press('Enter');
  await expect(drawer.getByRole('heading', { name: 'Alpha handbook', exact: true })).toBeVisible();
  await expect(drawer).toHaveAttribute('aria-modal', 'true');
  await expect(search).toHaveCount(0);
  await expect(page.locator('acorn-split-layout.agents-workspace-split')).toHaveAttribute('view', 'primary');
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(drawer.getByRole('button', { name: 'Close knowledge base details', exact: true })).toBeInViewport();
  await page.keyboard.press('Escape');
  await expect(drawer).toHaveCount(0);
  await expect(search).toHaveValue('Alpha');
  await expect(launcher).toBeFocused();
});


test('the hosted MCP catalog opens as a drawer and returns focus to Add MCP', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await installMcpCatalog(page);
  await openMcpCatalog(page);
  await expect(mcpCatalog(page)).toBeVisible();
  await expect(companion(page)).not.toHaveCSS('box-shadow', 'none');
  await backdrop(page).click({ position: { x: 24, y: 104 } });
  await expect(mcpCatalog(page)).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Add MCP', exact: true })).toBeFocused();
});

test('the drawer follows the inline end in a right-to-left workspace', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await installMentionDetails(page);
  await page.goto('/configuration/mentions');
  await page.locator('html').evaluate((element: HTMLElement) => { element.dir = 'rtl'; });
  await page.getByRole('button', { name: 'View Priority details', exact: true }).press('Enter');

  const drawer = page.locator('.agents-workspace-companion');
  await expect(drawer).not.toHaveCSS('box-shadow', 'none');
  await expect(drawer).toHaveCSS('transform', 'none');
  const pageBounds = (await page.locator('.agents-main').boundingBox())!;
  const drawerBounds = (await drawer.boundingBox())!;
  expect(drawerBounds.x).toBeCloseTo(pageBounds.x);
  expect(drawerBounds.x + drawerBounds.width).toBeLessThan(pageBounds.x + pageBounds.width);
  await backdrop(page).click({ position: { x: 1416, y: 104 } });
  await expect(drawer).toHaveCount(0);
});

async function checkUnsavedPrompt(page: Page, field: Locator, title: string, launcher: Locator) {
  await field.fill('Unsaved drawer changes');
  const confirmation = page.getByRole('alertdialog', { name: title, exact: true });
  await page.mouse.click(24, 104);
  await confirmation.getByRole('button', { name: 'Keep editing', exact: true }).click();
  await expect(field).toHaveValue('Unsaved drawer changes');
  await expect(field).toBeFocused();
  await page.mouse.click(24, 104);
  await confirmation.getByRole('button', { name: 'Discard changes', exact: true }).click();
  await expect(companion(page)).toHaveCount(0);
  await expect(launcher).toBeFocused();
}

for (const editor of toolsEditors) {
  test(`${editor.catalog} protects dirty settings and restores focus at both widths`, async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await editor.install(page);
    await page.goto(editor.path);
    const launcher = page.getByRole('button', { name: editor.launcher, exact: true });
    const panel = companion(page).getByRole('region', { name: editor.panel, exact: true });
    const field = companion(page).getByLabel(editor.field, { exact: true });
    await launcher.click();
    await expect(panel).toBeVisible();
    await editor.expand(page);
    await checkUnsavedPrompt(page, field, 'Unsaved changes', launcher);

    await page.setViewportSize({ width: 390, height: 844 });
    await launcher.click();
    await expect(companion(page).getByRole('heading', { name: editor.heading, exact: true })).toBeInViewport();
    await expect(page.getByRole('table', { name: editor.catalog, exact: true })).toBeHidden();
    await editor.expand(page);
    await field.fill('Narrow drawer draft');
    await page.keyboard.press('Escape');
    await page.getByRole('alertdialog', { name: 'Unsaved changes', exact: true })
      .getByRole('button', { name: 'Discard changes', exact: true }).click();
    await expect(launcher).toBeFocused();
    await expect(panel).toHaveCount(0);
  });
}

test('an outside click preserves the artifact draft and dismissal asks before discarding', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const api = await installArtifacts(page);
  await page.goto('/configuration/artifacts');
  const launcher = page.getByRole('button', { name: 'New artifact', exact: true });
  const intake = page.getByRole('dialog', { name: 'New artifact', exact: true });
  const confirmation = page.getByRole('alertdialog', { name: 'Unsaved artifact changes', exact: true });
  const name = intake.getByRole('textbox', { name: 'Name (required)', exact: true });
  await launcher.click();
  await name.fill('Unsaved artifact changes');

  await page.mouse.click(24, 104);
  await expect(name).toHaveValue('Unsaved artifact changes');
  await expect(launcher).toHaveCount(0);
  await expect(confirmation).toHaveCount(0);
  await page.keyboard.press('Tab');
  expect(await intake.evaluate(dialog => dialog.contains(document.activeElement))).toBe(true);

  await name.press('Escape');
  await confirmation.getByRole('button', { name: 'Keep editing', exact: true }).click();
  await expect(name).toHaveValue('Unsaved artifact changes');
  await expect(name).toBeFocused();
  await intake.getByRole('button', { name: 'Close new artifact', exact: true }).click();
  await confirmation.getByRole('button', { name: 'Discard changes', exact: true }).click();
  await expect(intake).toHaveCount(0);
  await expect(launcher).toBeFocused();
  expect(api.calls.every(call => call.method === 'GET')).toBe(true);
});

test('clicking outside dirty tool details uses its unsaved-changes prompt', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await installSettings(page);
  await page.goto('/configuration/tools');
  const launcher = page.getByRole('button', { name: 'View Fetch customer', exact: true });
  await launcher.click();
  await edit(page);
  await checkUnsavedPrompt(page, toolPanel(page).getByRole('textbox', { name: 'Description', exact: true }), 'Unsaved changes', launcher);
});

test('clicking outside a dirty skill uses its unsaved-changes prompt', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await installSkillDetails(page);
  await page.goto('/configuration/skills');
  const launcher = page.getByRole('button', { name: 'Open appointment-scheduling', exact: true });
  await launcher.click();
  await companion(page).getByRole('button', { name: 'Edit', exact: true }).click();
  await checkUnsavedPrompt(page, companion(page).getByRole('textbox', { name: 'Description', exact: true }), 'Unsaved skill changes', launcher);
});

test('clicking outside a dirty guardrail uses its unsaved-changes prompt', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await installGuardrails(page);
  await openGuardrails(page);
  await openGuardrail(page, 'Adherence detection');
  await editGuardrail(page);
  await guardrailPanel(page).getByRole('textbox', { name: 'Policy (required)', exact: true }).fill('An unrelated guardrail draft');
  await clickSettledClose(guardrailPanel(page).getByRole('button', { name: 'Close guardrail details', exact: true }));
  await openGuardrail(page);
  await editGuardrail(page);
  const launcher = page.getByRole('button', { name: 'PII detection', exact: true });
  await checkUnsavedPrompt(page, guardrailPanel(page).getByRole('textbox', { name: 'Policy (required)', exact: true }), 'Unsaved guardrail changes', launcher);
  await openGuardrail(page, 'Adherence detection');
  await expect(guardrailPanel(page).getByRole('textbox', { name: 'Policy (required)', exact: true })).toHaveValue('An unrelated guardrail draft');
});

test('clicking outside a dirty mention uses its unsaved-changes prompt', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await installMentionEditor(page);
  await page.goto('/configuration/mentions');
  await editMention(page);
  const launcher = page.getByRole('button', { name: 'View Priority details', exact: true });
  await checkUnsavedPrompt(page, mentionEditor(page).getByRole('textbox', { name: 'Description', exact: true }), 'Unsaved mention changes', launcher);
});
