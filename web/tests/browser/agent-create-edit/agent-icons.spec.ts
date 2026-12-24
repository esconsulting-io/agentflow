import type { Page } from '@playwright/test';
import { acornWarnings, agentsReady, connect, expect, expectBody, expectNoWrites, mark, openSpecialist, rootId, specialistId, test, wirePaths } from './helpers';
import { seedCreationCatalogs } from '../../fixtures/sdk/create';
import { clickSettledClose } from '../drawer-actions';

const id = '33333333-4444-5555-6666-777777777777';
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=', 'base64');
const field = (page: Page) => page.getByRole('group', { name: 'Icon & color' });
const drawer = (page: Page) => page.getByRole('dialog', { name: 'Manage tenant icons', exact: true });
const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true });
const input = (page: Page, name: string) => page.getByRole('textbox', { name, exact: true });
const iconRow = (page: Page, name: string) => button(page, 'View ' + name);
async function iconAction(page: Page, action: 'Rename' | 'Delete') {
  await page.getByRole('button', { name: /^Actions for / }).click();
  await page.getByRole('menuitem', { name: action, exact: true }).click();
}
async function renameIcon(page: Page, name: string) {
  await button(page, 'Edit icon').click();
  await expect(drawer(page).getByRole('form', { name: 'Edit icon' }).getByRole('textbox', { name: 'Icon name' })).toBeFocused();
  await input(page, 'Icon name (required)').fill(name);
  await button(page, 'Save').click();
  await expect(drawer(page).getByRole('form', { name: 'Edit icon' })).toBeHidden();
  await expect(iconRow(page, name)).toBeVisible();
}
async function manage(page: Page) {
  await button(page, 'Icon').click();
  await button(page, 'Manage tenant icons').click();
  await expect(page.getByRole('listbox')).toBeHidden();
  await expect(drawer(page)).toBeVisible();
  await expect(drawer(page).locator('[data-acorn-drawer-title]')).toHaveText('Manage tenant icons');
}
async function closeManager(page: Page) {
  await clickSettledClose(drawer(page).getByRole('button', { name: 'Close drawer' }));
  await expect(drawer(page)).toBeHidden();
  await expect(button(page, 'Icon')).toBeFocused();
}
async function choose(page: Page, name: string) {
  await button(page, 'Icon').click();
  await page.getByRole('combobox', { name: 'Search icons' }).fill(name);
  await page.getByRole('option', { name, exact: true }).click();
  await expect(button(page, 'Icon')).toContainText(name);
  await expect(page.getByRole('combobox', { name: 'Search icons' })).toBeHidden();
  await expect(page.getByRole('listbox')).toBeHidden();
}

async function tenant(page: Page, manage = true) {
  const state = { name: '', uploaded: '', writes: [] as string[], used: false, fail: false, max: 100 };
  await page.route('**/api/v1/icons**', async route => {
    const request = route.request(), method = request.method(), path = new URL(request.url()).pathname;
    if (method !== 'GET') state.writes.push(method);
    if (path.endsWith('/image')) return route.fulfill({ contentType: 'image/png', body: png });
    if (method === 'GET') {
      if (state.fail) return route.fulfill({ status: 503, json: { message: 'Unavailable' } });
      return route.fulfill({ json: { icons: state.name ? [{ id, name: state.name }] : [], can_manage: manage, max_icons: state.max, max_upload_bytes: 1048576 } });
    }
    if (method === 'POST') {
      const body = await new Request(request.url(), { method, headers: request.headers(), body: new Uint8Array(request.postDataBuffer()!) }).formData();
      state.uploaded = (body.get('file') as File).name;
      state.name = String(body.get('name'));
    } else if (method === 'PATCH') state.name = request.postDataJSON().name;
    else if (method === 'DELETE') {
      if (state.used) return route.fulfill({ status: 409, json: { message: 'In use' } });
      state.name = '';
      return route.fulfill({ status: 204 });
    }
    return route.fulfill({ json: { id, name: state.name } });
  });
  return state;
}

test('main agent can save a named color and built-in icon together, then discard a Crew selection', async ({ page, context }) => {
  const { api } = await connect(context, page);
  await agentsReady(page);
  await page.getByRole('link', { name: 'SDK Coordinator', exact: true }).click();
  const since = mark(api);
  await choose(page, 'Calendar');
  await button(page, 'Icon color, Blue').click();
  await page.getByRole('button', { name: /^Orange,/ }).click();
  await button(page, 'Save config').click();
  expect(await expectBody(api, 'PATCH ' + wirePaths.root, since)).toEqual({ icon: 'calendar', icon_color: 'orange' });
  await expect(button(page, 'Save config')).toBeHidden();
  await expect(button(page, 'Icon color, Orange')).toBeVisible();
  await expect(page.locator('#agents-page-heading [data-record-icon="calendar"]')).toBeVisible();
  expect(api.configs[rootId].icon_color).toBe('orange');
  await choose(page, 'Crew: Lead');
  await expect(field(page).getByRole('button', { name: /Icon color/ })).toHaveCount(0);
  await expect(field(page).locator('button img').first()).toHaveAttribute('src', '/agent-icons/crew-lead.svg');
  await button(page, 'Clear').click();
  await expect(button(page, 'Icon')).toHaveText('Calendar');
  await expect(button(page, 'Icon color, Orange')).toBeVisible();
});

test('management uploads and edits a custom icon before the main picker selects it, with recovery for deletion', async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const { api } = await connect(context, page);
  const state = await tenant(page);
  await openSpecialist(page);
  await manage(page);
  await expect(drawer(page)).toContainText('No custom icons yet');
  await button(page, 'Upload icon').click();
  const name = input(page, 'Icon name (required)'), upload = button(page, 'Upload');
  await name.fill('  North region  ');
  await expect(upload).toBeDisabled();
  const file = drawer(page).locator('input[type=file]');
  await file.setInputFiles({ name: 'big.png', mimeType: 'image/png', buffer: Buffer.alloc(1048577) });
  await expect(drawer(page).getByRole('alert')).toContainText('1 MiB');
  await expect(upload).toBeDisabled();
  await file.setInputFiles({ name: 'badge.svg', mimeType: 'image/svg+xml', buffer: Buffer.from('<svg xmlns="http://www.w3.org/2000/svg"><circle cx="4" cy="4" r="3"/></svg>') });
  await upload.click();
  await expect(iconRow(page, 'North region')).toBeVisible();
  await expect(drawer(page).getByRole('status').filter({ hasText: 'Icon uploaded.' })).toBeVisible();
  expect(state.uploaded).toBe('badge.svg');
  await expect(drawer(page).locator('button img').first()).toHaveJSProperty('naturalWidth', 1);
  await iconRow(page, 'North region').click();
  await renameIcon(page, 'North office');
  await closeManager(page);
  await expect(button(page, 'Icon')).toHaveText('Select icon');
  await expect(button(page, 'Save config')).toBeHidden();
  await button(page, 'Icon').click();
  const custom = page.getByRole('option', { name: 'North office', exact: true });
  await expect(custom).toBeInViewport();
  await expect(custom.locator('img')).toHaveJSProperty('naturalWidth', 1);
  await expect(page.getByRole('option', { name: 'North region', exact: true })).toHaveCount(0);
  await custom.click();
  await expect(page.getByRole('button', { name: /Icon color/ })).toHaveCount(0);
  await expect(button(page, 'Icon')).toContainText('North office');
  expect(state.writes).toEqual(['POST', 'PATCH']);
  expect(api.configs[specialistId].icon).toBeNull();
  const since = mark(api);
  await button(page, 'Save config').click();
  expect(await expectBody(api, 'PATCH ' + wirePaths.specialist, since)).toEqual({ icon: id });
  await expect(page.locator('#agents-page-heading img')).toHaveJSProperty('naturalWidth', 1);
  await expect(button(page, 'Save config')).toBeHidden();
  state.used = true;
  await manage(page);
  await iconRow(page, 'North office').click();
  await iconAction(page, 'Delete');
  const dialog = page.getByRole('alertdialog');
  await expect(dialog).toContainText('North office');
  await dialog.getByRole('button', { name: 'Cancel' }).click();
  expect(state.writes).toEqual(['POST', 'PATCH']);
  await iconAction(page, 'Delete');
  await dialog.getByRole('button', { name: 'Delete icon' }).click();
  await expect(dialog).toBeHidden();
  await expect(drawer(page).getByRole('alert')).toContainText('Couldn’t delete');
  await closeManager(page);
  await expect(button(page, 'Icon')).toContainText('North office');
  await choose(page, 'Calendar');
  await button(page, 'Save config').click();
  await expect(button(page, 'Save config')).toBeHidden();
  state.used = false;
  await choose(page, 'North office');
  await manage(page);
  await iconRow(page, 'North office').click();
  await iconAction(page, 'Delete');
  await dialog.getByRole('button', { name: 'Delete icon' }).click();
  await expect(drawer(page).getByRole('status').filter({ hasText: 'Icon deleted.' })).toBeVisible();
  await closeManager(page);
  await expect(button(page, 'Icon')).toHaveText('Calendar');
  await expect(button(page, 'Save config')).toBeHidden();
  expect(api.configs[specialistId].icon).toBe('calendar');
  expect(state.name).toBe('');
  expect(warnings).toEqual([]);
});

test('a PNG dropped into New agent uploads to the library independently of creation', async ({ page, context }) => {
  const { api } = await connect(context, page, undefined, fixture => seedCreationCatalogs(fixture.state));
  const state = await tenant(page);
  await agentsReady(page);
  await button(page, 'New agent').click();
  await input(page, 'Name (required)').fill('Draft planner');
  await manage(page);
  await button(page, 'Upload icon').click();
  await input(page, 'Icon name (required)').fill('West coast');
  const files = await page.evaluateHandle(bytes => {
    const transfer = new DataTransfer();
    transfer.items.add(new File([new Uint8Array(bytes)], 'coast.png', { type: 'image/png' }));
    return transfer;
  }, [...png]);
  await drawer(page).locator('acorn-file-upload').dispatchEvent('drop', { dataTransfer: files });
  await files.dispose();
  await button(page, 'Upload').click();
  await expect(iconRow(page, 'West coast')).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(drawer(page)).toBeHidden();
  await expect(input(page, 'Name (required)')).toHaveValue('Draft planner');
  await expect(button(page, 'Icon')).toBeFocused();
  await expect(button(page, 'Icon')).toHaveText('Select icon');
  await choose(page, 'West coast');
  expect(state.uploaded).toBe('coast.png');
  await button(page, 'Close dialog').click();
  await button(page, 'New agent').click();
  await expect(button(page, 'Icon')).toHaveText('Select icon');
  await choose(page, 'West coast');
  expect(state.writes).toEqual(['POST']);
  expectNoWrites(api);
});

test('an editor without management rights can retry the tenant library and use it for creation', async ({ page, context }) => {
  const { api } = await connect(context, page, undefined, fixture => seedCreationCatalogs(fixture.state));
  const state = await tenant(page, false);
  state.name = 'Field work';
  state.fail = true;
  await agentsReady(page);
  await button(page, 'New agent').click();
  await expect(field(page).getByRole('alert')).toContainText('couldn’t load');
  state.fail = false;
  await button(page, 'Icon').click();
  await expect(page.getByRole('option', { name: 'Field work' })).toBeVisible();
  await expect(button(page, 'Manage tenant icons')).toHaveCount(0);
  await page.getByRole('option', { name: 'Field work' }).click();
  await input(page, 'Name (required)').fill('Region planner');
  await input(page, 'Description (required)').fill('Plan a visit.');
  await button(page, 'Create agent').click();
  expect(await expectBody(api, 'POST ' + wirePaths.agents)).toMatchObject({ icon: id });
  await expect(page.locator('#agents-page-heading img')).toHaveJSProperty('naturalWidth', 1);
  expect(state.writes).toEqual([]);
});

test('losing management rights during an edit keeps the draft and explains why the drawer closed', async ({ page, context }) => {
  const { api } = await connect(context, page);
  const state = await tenant(page);
  state.name = 'Operations';
  await openSpecialist(page);
  await choose(page, 'Calendar');
  await manage(page);
  await iconRow(page, state.name).click();
  await button(page, 'Edit icon').click();
  await input(page, 'Icon name (required)').fill('Dispatch');
  await page.route('**/api/v1/icons/' + id, route => route.fulfill({ status: 403, json: { detail: 'Forbidden' } }));
  await page.route('**/api/v1/icons', route => route.fulfill({
    json: { icons: [{ id, name: state.name }], can_manage: false, max_icons: 100, max_upload_bytes: 1048576 },
  }));
  await button(page, 'Save').click();
  await expect(drawer(page)).toBeHidden();
  await expect(field(page).getByRole('alert')).toContainText('permission');
  await expect(button(page, 'Icon')).toHaveText('Calendar');
  await button(page, 'Icon').click();
  await expect(page.getByRole('option', { name: 'Operations' })).toBeVisible();
  await expect(button(page, 'Manage tenant icons')).toHaveCount(0);
  expectNoWrites(api);
});

test('the library limit prevents uploading and long names fit the phone layout', async ({ page, context }) => {
  await connect(context, page);
  const state = await tenant(page);
  state.max = 1;
  state.name = 'A'.repeat(100);
  await openSpecialist(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await choose(page, state.name);
  await manage(page);
  await expect(drawer(page)).toContainText('reached its limit');
  await expect(button(page, 'Upload icon')).toHaveCount(0);
  await expect(iconRow(page, state.name)).toBeInViewport();
  await iconRow(page, state.name).click();
  await expect(button(page, 'Back to icons')).toBeInViewport();
  await expect(button(page, 'Actions for ' + state.name)).toBeInViewport();
  await expect(drawer(page).getByRole('heading', { name: state.name })).toBeInViewport();
  await button(page, 'Back to icons').click();
  await expect(iconRow(page, state.name)).toBeFocused();
  expect(await drawer(page).evaluate(node => node.scrollWidth <= node.clientWidth + 1)).toBe(true);
  await closeManager(page);
  const rect = await field(page).boundingBox();
  expect(rect!.x).toBeGreaterThanOrEqual(0);
  expect(rect!.x + rect!.width).toBeLessThanOrEqual(390);
  expect(await field(page).evaluate(node => node.scrollWidth <= node.clientWidth + 1)).toBe(true);
});

test('the settings action stays below the scrolling icon list and is reachable from search by keyboard', async ({ page, context }) => {
  await connect(context, page);
  await tenant(page);
  await openSpecialist(page);
  const action = button(page, 'Manage tenant icons');
  await expect(action).toBeHidden();
  await button(page, 'Icon').click();
  await expect(action.locator('[data-acorn-icon="settings"]')).toBeVisible();
  const before = await action.boundingBox();
  await page.getByRole('option').last().scrollIntoViewIfNeeded();
  await expect(action).toBeInViewport();
  expect((await action.boundingBox())!.y).toBeCloseTo(before!.y);
  const search = page.getByRole('combobox', { name: 'Search icons' });
  await search.fill('No such icon');
  await expect(page.getByRole('option')).toHaveCount(0);
  await expect(action).toBeVisible();
  await search.press('Tab');
  await expect(button(page, 'Clear search')).toBeFocused();
  await page.keyboard.press('Tab');
  await expect(action).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(action).toBeHidden();
  await expect(drawer(page).getByRole('heading', { name: 'Manage tenant icons' })).toBeFocused();
  await closeManager(page);
  await button(page, 'Icon').click();
  await expect(search).toHaveValue('');
  await expect(page.getByRole('option').first()).toBeVisible();
});

test('managing another tenant icon keeps the pending agent selection', async ({ page, context }) => {
  const { api } = await connect(context, page);
  const state = await tenant(page);
  state.name = 'West office';
  await openSpecialist(page);
  await choose(page, 'Calendar');
  await manage(page);
  await iconRow(page, 'West office').click();
  await expect(iconRow(page, 'West office')).toBeInViewport();
  await expect(button(page, 'Use icon')).toHaveCount(0);
  await expect(button(page, 'Edit icon')).toBeInViewport();
  await renameIcon(page, 'West coast');
  await closeManager(page);
  await expect(button(page, 'Icon')).toHaveText('Calendar');
  await expect(button(page, 'Save config')).toBeVisible();
  expectNoWrites(api);
  expect(state.writes).toEqual(['PATCH']);
});

test('phone search and Back keep the filter and only the main picker selects custom icons', async ({ page, context }) => {
  const { api } = await connect(context, page);
  const state = await tenant(page);
  state.name = 'Field work';
  await openSpecialist(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await manage(page);
  const search = drawer(page).getByRole('searchbox', { name: 'Search tenant icons' });
  await search.fill('Calendar');
  await expect(drawer(page)).toContainText('No matching icons');
  await expect(iconRow(page, state.name)).toBeHidden();
  await search.fill('fIeLd');
  await iconRow(page, state.name).click();
  await expect(search).toBeHidden();
  await expect(button(page, 'Edit icon')).toBeInViewport();
  await button(page, 'Edit icon').click();
  await expect(drawer(page).getByRole('textbox', { name: 'Icon name' })).toHaveValue(state.name);
  await expect(button(page, 'Save')).toBeInViewport();
  await button(page, 'Cancel').click();
  await expect(button(page, 'Edit icon')).toBeFocused();
  await button(page, 'Back to icons').click();
  await expect(search).toHaveValue('fIeLd');
  await expect(iconRow(page, state.name)).toBeFocused();
  await iconRow(page, state.name).press('Enter');
  await button(page, 'Back to icons').click();
  await closeManager(page);
  await expect(button(page, 'Icon')).toHaveText('Select icon');
  await choose(page, 'Field work');
  await expect(button(page, 'Save config')).toBeVisible();
  expect(state.writes).toEqual([]);
  expectNoWrites(api);
});

test('editing a selected icon retries the name change without changing the agent draft', async ({ page, context }) => {
  const { api } = await connect(context, page);
  const state = await tenant(page);
  state.name = 'Home office';
  await openSpecialist(page);
  await choose(page, state.name);
  await manage(page);
  await iconRow(page, state.name).click();
  await button(page, 'Edit icon').click();
  const editor = drawer(page);
  await expect(editor.getByRole('form', { name: 'Edit icon' })).toBeVisible();
  await expect(page.getByRole('dialog', { name: 'Edit icon', exact: true })).toHaveCount(0);
  const name = editor.getByRole('textbox', { name: 'Icon name' });
  const save = editor.getByRole('button', { name: 'Save', exact: true });
  await expect(name).toHaveValue('Home office');
  await expect(save).toBeDisabled();
  await name.fill('   ');
  await expect(save).toBeDisabled();
  await name.fill('Headquarters');
  await page.route('**/api/v1/icons/' + id, route => route.fulfill({ status: 409, json: { message: 'Name in use' } }), { times: 1 });
  await save.click();
  await expect(editor.getByRole('alert')).toContainText('Couldn’t rename');
  await expect(name).toHaveValue('Headquarters');
  await name.fill('Main office');
  const pending = Promise.withResolvers<void>();
  await page.route('**/api/v1/icons/' + id, async route => {
    await pending.promise;
    await route.fallback();
  }, { times: 1 });
  await name.press('Enter');
  try {
    await expect(button(page, 'Cancel')).toBeDisabled();
    await page.keyboard.press('Escape');
    await expect(name).toHaveValue('Main office');
    await expect(page.getByRole('alertdialog')).toHaveCount(0);
  } finally {
    pending.resolve();
  }
  await expect(iconRow(page, 'Main office')).toBeVisible();
  await expect(button(page, 'Edit icon')).toBeFocused();
  await closeManager(page);
  await expect(button(page, 'Icon')).toHaveText('Main office');
  expectNoWrites(api);
  expect(state.writes).toEqual(['PATCH']);
});

test('discarding an icon rename leaves the original artwork and name in the collection', async ({ page, context }) => {
  await connect(context, page);
  const state = await tenant(page);
  state.name = 'Regional office';
  await openSpecialist(page);
  await manage(page);
  await iconRow(page, state.name).click();
  await iconAction(page, 'Rename');
  const name = drawer(page).getByRole('textbox', { name: 'Icon name' });
  await expect(name).toBeFocused();
  await expect(name).toHaveValue(state.name);
  await name.fill('Central office');
  await name.press('Escape');
  await button(page, 'Keep editing').click();
  await expect(name).toHaveValue('Central office');
  await button(page, 'Cancel').click();
  await button(page, 'Discard changes').click();
  await expect(button(page, 'Edit icon')).toBeFocused();
  await expect(iconRow(page, state.name)).toBeVisible();
  expect(state.writes).toEqual([]);
});

test('switching icons guards unsaved name changes and opens the requested preview after discard', async ({ page, context }) => {
  await connect(context, page);
  const state = await tenant(page);
  const icons = [{ id, name: 'West' }, { id: '11111111-4444-5555-6666-777777777777', name: 'East' }];
  await page.route('**/api/v1/icons', route => route.fulfill({
    json: { icons, can_manage: true, max_icons: 100, max_upload_bytes: 1048576 },
  }));
  await openSpecialist(page);
  await manage(page);
  await iconRow(page, 'West').click();
  await button(page, 'Edit icon').click();
  const name = drawer(page).getByRole('textbox', { name: 'Icon name' });
  await name.fill('West coast');
  await iconRow(page, 'East').click();
  await button(page, 'Keep editing').click();
  await expect(name).toHaveValue('West coast');
  await iconRow(page, 'East').click();
  await button(page, 'Discard changes').click();
  await expect(drawer(page).getByRole('heading', { name: 'East', exact: true })).toBeVisible();
  await button(page, 'Edit icon').click();
  await expect(name).toHaveValue('East');
  await expect(iconRow(page, 'West')).toBeVisible();
  expect(state.writes).toEqual([]);
});

test('the drawer stays open during an upload and confirms discarding unsent fields on close', async ({ page, context }) => {
  const { api } = await connect(context, page);
  const state = await tenant(page);
  const pending = Promise.withResolvers<void>();
  await page.route('**/api/v1/icons', async route => {
    if (route.request().method() === 'POST') await pending.promise;
    await route.fallback();
  });
  await openSpecialist(page);
  await manage(page);
  await button(page, 'Upload icon').click();
  await input(page, 'Icon name (required)').fill('East office');
  await drawer(page).locator('input[type=file]').setInputFiles({ name: 'east.png', mimeType: 'image/png', buffer: png });
  await input(page, 'Icon name (required)').press('Enter');
  try {
    await expect(button(page, 'Close drawer')).toBeDisabled();
    await page.keyboard.press('Escape');
    await expect(drawer(page)).toBeVisible();
  } finally {
    pending.resolve();
  }
  await expect(iconRow(page, 'East office')).toBeVisible();
  await button(page, 'Upload icon').click();
  await input(page, 'Icon name (required)').fill('Unsent name');
  await page.keyboard.press('Escape');
  await button(page, 'Keep editing').click();
  await expect(input(page, 'Icon name (required)')).toHaveValue('Unsent name');
  await button(page, 'Close drawer').click();
  await button(page, 'Discard changes').click();
  await expect(drawer(page)).toBeHidden();
  await manage(page);
  await button(page, 'Upload icon').click();
  await expect(input(page, 'Icon name (required)')).toHaveValue('');
  await closeManager(page);
  await expect(button(page, 'Icon')).toHaveText('Select icon');
  await expect(button(page, 'Save config')).toBeHidden();
  await choose(page, 'East office');
  expect(state.writes).toEqual(['POST']);
  expectNoWrites(api);
});
