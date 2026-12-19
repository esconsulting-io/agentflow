import { expect, test } from '@playwright/test';
import { installTools } from './tools-fixture';
import { toolCreateButton } from './tools-creation-actions';
import { installMcpSettings } from './mcp-settings-fixture';
import { installModelAccess, keyMode } from './model-access-fixture';

test('disabled Create explains itself on hover and focus without surrounding copy or activation', async ({ page }) => {
  const api = await installTools(page); api.host.permissions.manage = false;
  await page.goto('/configuration/tools');
  const create = toolCreateButton(page), reason = page.getByText('Only an admin can add tools.', { exact: true });
  await expect(create).toBeDisabled(); await expect(reason).toBeHidden();
  await create.hover(); await expect(reason).toBeVisible();
  await page.screenshot({ path: test.info().outputPath('disabled-create-tooltip.png') });
  await expect(create).toHaveAccessibleDescription('Only an admin can add tools.');
  await page.keyboard.press('Escape'); await expect(reason).toBeHidden();
  await page.mouse.move(0, 0); await page.keyboard.press('Tab'); await create.focus();
  await expect(create).toBeFocused(); await expect(reason).toBeVisible();
  await create.press('Enter'); await create.press('Space'); await create.dispatchEvent('click');
  await expect(page.getByRole('menu', { name: 'Create tool', exact: true })).toBeHidden();
  await expect(page.locator('#tool-upload-panel')).toHaveCount(0);
  await page.keyboard.press('Escape'); await expect(reason).toBeHidden(); await expect(create).toBeFocused();
  expect(api.calls.every(call => call.method === 'GET')).toBe(true);
  await page.screenshot({ path: test.info().outputPath('disabled-create.png') });
});

test('standard Collection actions keep their disabled reasons out of the visible page', async ({ page }) => {
  const service = await installMcpSettings(page); service.api.host.permissions.manage = false;
  await page.goto('/configuration/tools?section=mcp-servers');
  const add = page.getByRole('button', { name: 'Add MCP', exact: true });
  const reason = page.getByText('This workspace has read-only MCPs settings.', { exact: true });
  await expect(add).toBeDisabled(); await expect(reason).toBeHidden(); await expect(page.getByRole('tooltip')).toHaveCount(0);
  await add.hover(); await expect(reason).toBeVisible();
  await page.keyboard.press('Escape'); await expect(reason).toBeHidden();
  await page.mouse.move(0, 0); await page.keyboard.press('Tab'); await add.focus();
  await expect(reason).toBeVisible(); await add.press('Enter');
  await expect(page.locator('#mcp-server-panel')).toHaveCount(0); expect(service.calls).toHaveLength(0);
});

test('unavailable model source editing explains its disabled options', async ({ page }) => {
  const api = await installModelAccess(page); api.host.capabilities.source = false;
  await page.goto('/configuration/model-access');
  const reason = 'Source updates are unavailable in this workspace.';
  const selection = keyMode(page);
  await expect(page.getByText(reason, { exact: true })).toBeVisible();
  await expect(selection).toHaveAccessibleDescription(new RegExp(reason.replace('.', '\.')));
  await expect(selection).toBeDisabled();
  await expect(selection).toHaveText('Platform keys');
  await expect(page.getByRole('button', { name: 'Save settings', exact: true })).toHaveCount(0);
  expect(api.calls.every(call => call.method === 'GET')).toBe(true);
});

test.describe('touch explanations', () => {
  test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });
  test('tapping disabled Create reveals its reason without opening its menu', async ({ page }) => {
    const api = await installTools(page); api.host.permissions.manage = false;
    await page.goto('/configuration/tools');
    const create = toolCreateButton(page), reason = page.getByText('Only an admin can add tools.', { exact: true });
    await expect(create).toBeDisabled();
    await expect(reason).toHaveAttribute('role', 'tooltip');
    await expect(reason).toBeHidden();
    await create.scrollIntoViewIfNeeded();
    const bounds = await create.boundingBox(); expect(bounds).not.toBeNull();
    await page.touchscreen.tap(bounds!.x + bounds!.width / 2, bounds!.y + bounds!.height / 2);
    await expect(reason).toBeVisible();
    await expect(page.getByRole('menu', { name: 'Create tool', exact: true })).toBeHidden();
    await page.touchscreen.tap(2, 2); await expect(reason).toBeHidden();
    expect(api.calls.every(call => call.method === 'GET')).toBe(true);
  });
});
