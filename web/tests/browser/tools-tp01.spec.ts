import { startupStatus } from "./startup-status";
import { viewportWidths } from './viewport-lanes';
import { expect, test } from "@playwright/test";
import { installTools, openToolsSection } from './tools-fixture';
import { toolsDeferred } from '../fixtures/tools-api';

test.beforeEach(async ({ page }) => {
  await page.route("**/api/runtime-config", async route => {
    const response = await route.fetch();
    const config = await response.json();
    await route.fulfill({ json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } } });
  });
});

test("Tools catalog tabs keep their table headers while records load", async ({ page }) => {
  const api = await installTools(page);
  await page.goto("/configuration/tools");
  await expect(page.getByRole("table", { name: "Tools", exact: true })).toBeVisible();

  for (const [tab, view, column, label] of [
    ["MCPs", "mcp-servers", "Server", "Loading MCPs…"],
    ["Integrations", "integrations", "Integration", "Loading integrations…"],
  ] as const) {
    const pending = toolsDeferred();
    api.beforeRead = requested => requested === view ? pending.promise : Promise.resolve();
    const table = page.getByRole("table", { name: tab, exact: true });
    try {
      await page.getByRole("tab", { name: tab, exact: true }).click();
      const header = table.getByRole("columnheader", { name: column, exact: true });
      await expect(header).toBeVisible();
      await expect(header.getByRole("button")).toBeDisabled();
      await expect(table.locator("acorn-loading-indicator")).toBeVisible();
      if (view === "mcp-servers") {
        await expect(table).toHaveAttribute("aria-busy", "true");
        const loading = page.getByRole("status").filter({ hasText: label });
        await expect(loading).toHaveCount(1);
        expect(await loading.evaluate(node => node.closest('[aria-busy="true"]'))).toBeNull();
      }
      await expect(page.getByRole("searchbox", { name: new RegExp(`Search ${tab}`, "i") })).toBeVisible();
    } finally { pending.resolve(); }
    await expect(table.getByRole("columnheader", { name: column, exact: true }).getByRole("button")).toBeEnabled();
    await expect(table.getByText(label, { exact: true })).toHaveCount(0);
  }
});

test("local/tool.catalog.group-filter.apply", async ({ page }) => {
  await page.goto("/configuration/tools");
  const table = page.getByRole("table", { name: "Tools", exact: true });
  await expect(table.locator("tbody tr")).toHaveCount(8);
  const picker = page.getByRole('group', { name: 'Filter tools' }).getByRole('button', { name: /^Group(?:: |$)/ });
  await test.step("TP01/tool.catalog.group-filter.apply/01", async () => {
    await expect(picker).toBeVisible();
    await picker.click();
    await page.getByRole("combobox", { name: "Search groups", exact: true }).fill("Customer");
    await page.getByRole("option", { name: "Customer data", exact: true }).click();
    await expect(table.locator("tbody tr")).toHaveCount(2);
    await expect(table).toContainText("Fetch customer");
    await expect(table).toContainText("Update customer");
    await page.getByRole("searchbox", { name: "Search tools", exact: true }).fill("fetch");
    await expect(table.locator("tbody tr")).toHaveCount(1);
    await expect(table).toContainText("Fetch customer");
    await page.getByRole("tab", { name: "MCPs", exact: true }).click();
    await page.getByRole("tab", { name: "Tools", exact: true }).click();
    await expect(table.locator("tbody tr")).toHaveCount(1);
    await expect(picker).toContainText("Customer data");
  });
});

test("local/tool.catalog.group-filter.clear", async ({ page }) => {
  await page.goto("/configuration/tools");
  const picker = page.getByRole('group', { name: 'Filter tools' }).getByRole('button', { name: /^Group(?:: |$)/ });
  await expect(picker).toBeVisible();
  await picker.click();
  await page.getByRole("option", { name: "Communication", exact: true }).click();
  const query = page.getByRole("searchbox", { name: "Search tools", exact: true });
  await query.fill("customer");
  await expect(page.getByRole("heading", { name: "No matching tools", exact: true })).toBeVisible();
  await test.step("TP01/tool.catalog.group-filter.clear/01", async () => {
    await page.getByRole("button", { name: "Remove Group filter", exact: true }).click();
    await expect(query).toHaveValue("customer");
    const table = page.getByRole("table", { name: "Tools", exact: true });
    await expect(table.locator("tbody tr")).toHaveCount(2);
    await expect(table).toContainText("Fetch customer");
    await expect(table).toContainText("Update customer");
    await expect(picker).toBeFocused();
  });
});

test('compact tools filters show their empty, open and selected states and compose with search', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.goto('/configuration/tools');
  const table = page.getByRole('table', { name: 'Tools', exact: true });
  const search = page.getByRole('searchbox', { name: 'Search tools', exact: true });
  const filters = page.getByRole('group', { name: 'Filter tools', exact: true });
  const collection = page.locator('acorn-collection').filter({ has: filters });
  await expect(collection.locator('acorn-filter-bar')).toBeVisible();
  const type = filters.getByRole('button', { name: /^Type(?:: |$)/ });
  const group = filters.getByRole('button', { name: /^Group(?:: |$)/ });
  const typeHeader = table.getByRole('columnheader', { name: 'Type', exact: true });
  await expect(table.locator('tbody tr')).toHaveCount(8);
  await expect(typeHeader).toBeVisible();
  await expect(table.getByRole('row', { name: /Search knowledge/ }).getByRole('cell', { name: 'System', exact: true })).toBeVisible();
  await expect(table.getByRole('row', { name: /Fetch customer/ }).getByRole('cell', { name: 'Custom', exact: true })).toBeVisible();
  await expect(type).toBeEnabled();
  await expect(group).toBeEnabled();
  const geometry = await type.evaluate(button => {
    const pill = button.closest('[data-filter-chip]')!;
    const bounds = pill.getBoundingClientRect();
    const style = getComputedStyle(pill);
    const icon = button.querySelector('[data-acorn-dropdown-caret]')!.getBoundingClientRect();
    const label = button.querySelector('[data-filter-chip-label]')!.getBoundingClientRect();
    return {
      iconGap: icon.left - label.right,
      iconSize: icon.width,
      iconInset: bounds.right - icon.right,
      iconCenter: bounds.right - (icon.left + icon.right) / 2,
      fontSize: parseFloat(style.fontSize),
      lineHeight: parseFloat(style.lineHeight),
      radius: parseFloat(style.borderTopLeftRadius),
      height: bounds.height,
    };
  });
  expect(geometry.radius).toBeCloseTo(geometry.height / 2, 1);
  expect(geometry.iconSize).toBeCloseTo(geometry.lineHeight, 1);
  expect(geometry.iconInset).toBeCloseTo(geometry.fontSize / 2, 1);
  expect(geometry.iconCenter).toBeCloseTo(geometry.radius, 1);
  await expect(filters.getByRole('button', { name: /^Creator(?:: |$)/ })).toHaveCount(0);
  const bounds = (await search.boundingBox())!;
  const crop = { x: (await filters.boundingBox())!.x - 10, y: bounds.y - 8, width: 480, height: 185 };
  const screenshots = process.env.AGENTFLOW_FILTER_SCREENSHOTS;
  if (screenshots) await page.screenshot({ path: test.info().outputPath('filters-empty.png'), clip: crop });
  await group.press('Enter');
  const chooser = filters.getByRole('combobox', { name: 'Search groups' });
  await expect(chooser).toBeFocused();
  await expect.poll(async () => (await chooser.boundingBox())!.y).toBeGreaterThan((await group.boundingBox())!.y);
  await expect(filters.getByRole('option', { name: 'Customer data', exact: true })).toBeVisible();
  if (screenshots) await page.screenshot({ path: test.info().outputPath('filters-open.png'), clip: crop });
  await chooser.fill('Customer');
  await chooser.press('ArrowDown');
  await chooser.press('Enter');
  await expect(group).toHaveAccessibleName('Group: Customer data');
  await chooser.press('Escape');
  await expect(group).toBeFocused();
  const selectedPill = filters.locator('[data-filter-chip]').filter({
    has: page.getByRole('button', { name: 'Group: Customer data', exact: true }),
  });
  const popup = selectedPill.getByRole('dialog');
  for (const direction of ['ltr', 'rtl']) {
    await page.evaluate(dir => { document.documentElement.dir = dir; }, direction);
    const gaps = await selectedPill.evaluate((pill, dir) => {
      const icon = pill.querySelector('[data-filter-chip-clear] svg')!.getBoundingClientRect();
      const label = pill.querySelector('[data-filter-chip-label]')!.getBoundingClientRect();
      const value = pill.querySelector('[data-filter-chip-value]')!;
      const divider = value.getBoundingClientRect();
      const selection = value.lastElementChild!.getBoundingClientRect();
      const border = parseFloat(getComputedStyle(value).borderInlineStartWidth);
      return dir === 'rtl'
        ? [icon.left - label.right, label.left - divider.right, divider.right - border - selection.right]
        : [label.left - icon.right, divider.left - label.right, selection.left - divider.left - border];
    }, direction);
    expect(gaps[0]).toBeCloseTo(geometry.iconGap, 1);
    expect(gaps.slice(1)).toEqual([8, 8]);
    await group.click();
    await expect(popup).toHaveAttribute('dir', direction);
    await expect(chooser).toBeFocused();
    await expect.poll(async () => {
      const menu = (await popup.boundingBox())!;
      const pill = (await selectedPill.boundingBox())!;
      const offset = direction === 'rtl' ? menu.x + menu.width - pill.x - pill.width : menu.x - pill.x;
      return Math.abs(offset);
    }).toBeLessThanOrEqual(1);
    await chooser.press('Escape');
    await expect(group).toBeFocused();
  }
  await page.evaluate(() => { document.documentElement.dir = 'ltr'; });
  expect(await group.getByText('Customer data', { exact: true }).evaluate(label => label.scrollWidth <= label.clientWidth + 1)).toBe(true);
  const clear = page.getByRole('button', { name: 'Clear filters', exact: true });
  await expect(clear).toBeVisible();
  await expect(clear.locator('..')).toHaveAttribute('size', 'xs');
  await page.mouse.move(0, 0);
  const appearance = await clear.evaluate(button => {
    const [first, last] = button.closest('acorn-collection')!.querySelectorAll('[data-filter-chip]');
    const firstBox = first.getBoundingClientRect();
    const lastBox = last.getBoundingClientRect();
    const colors = (element: Element) => {
      const { backgroundColor, borderTopColor, color } = getComputedStyle(element);
      return { backgroundColor, borderTopColor, color };
    };
    return {
      pillGap: lastBox.left - firstBox.right,
      clearGap: button.getBoundingClientRect().left - lastBox.right,
      first: colors(first.querySelector('[data-filter-chip-surface]')!),
      last: colors(last.querySelector('[data-filter-chip-surface]')!),
      clear: colors(button),
    };
  });
  expect.soft(appearance.clearGap).toBe(appearance.pillGap);
  expect.soft(appearance.first).toEqual(appearance.clear);
  expect.soft(appearance.last).toEqual(appearance.clear);
  await expect.poll(async () => (await filters.boundingBox())!.width).toBeLessThan(bounds.width);
  await expect(table.locator('tbody tr')).toHaveCount(2);
  await search.fill('fetch');
  await expect(table.locator('tbody tr')).toHaveCount(1);
  await expect(table).toContainText('Fetch customer');
  if (screenshots) {
    await group.evaluate(button => (button as HTMLButtonElement).blur());
    await page.screenshot({ path: test.info().outputPath('filters-selected.png'), clip: crop });
  }
  await type.press('Enter');
  const types = filters.getByRole('listbox');
  await expect(types).toBeFocused();
  await expect(types).toHaveCSS('outline-style', 'none');
  await expect(types.getByRole('option')).toHaveText(['System', 'Custom']);
  const system = types.getByRole('option', { name: 'System', exact: true });
  const custom = types.getByRole('option', { name: 'Custom', exact: true });
  await system.click();
  await expect(page.getByRole('heading', { name: 'No matching tools', exact: true })).toBeVisible();
  await custom.click();
  await expect(system).toHaveAttribute('aria-selected', 'true');
  await expect(custom).toHaveAttribute('aria-selected', 'true');
  await expect(type).toHaveAccessibleName('Type: 2 types');
  await expect(table.locator('tbody tr')).toHaveCount(1);
  await system.click();
  await expect(type).toHaveAccessibleName('Type: Custom');
  await types.press('Escape');
  await filters.getByRole('button', { name: 'Remove Type filter', exact: true }).click();
  await expect(type).toBeFocused();
  await filters.getByRole('button', { name: 'Remove Group filter', exact: true }).press('Enter');
  await expect(group).toHaveAccessibleName('Group');
  await expect(group).toBeFocused();
  await expect(search).toHaveValue('fetch');
  await expect(table.locator('tbody tr')).toHaveCount(1);

  await page.setViewportSize({ width: 390, height: 844 });
  await expect(typeHeader).toBeHidden();
  await expect(type).toBeVisible();
  await expect(table.getByRole('columnheader', { name: 'Enabled', exact: true })).toBeInViewport();
  await page.setViewportSize({ width: 1280, height: 800 });
  await expect(typeHeader).toBeVisible();
});

test("local/tool.workspace.context.guard", async ({ page }) => {
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  const listRequests: string[] = [];
  await page.route("**/demo/tools/host.json*", async route => {
    await pending;
    await route.fulfill({ json: { state: "ready", permissions: { manage: true, approval: true, execute: true }, mainAgentId: "agent-main" } });
  });
  page.on("request", request => { if (/\/demo\/tools\/(tools|mcp-servers|integrations)\.json/.test(request.url())) listRequests.push(request.url()); });
  await page.goto("/configuration/tools");
  await test.step("TP01/tool.workspace.context.guard/01", async () => {
    await expect(startupStatus(page)).toBeVisible();
    await expect(page.getByRole("status").filter({ hasText: "Checking Tools workspace…" })).toHaveCount(0);
    await expect(page.getByRole("table", { name: "Tools", exact: true })).toHaveCount(0);
    expect(listRequests).toEqual([]);
  });
  await test.step("TP01/tool.workspace.context.guard/02", async () => {
    release();
    await expect(page.getByRole("table", { name: "Tools", exact: true }).locator("tbody tr")).toHaveCount(8);
    await expect(page.getByText("Checking Tools workspace…", { exact: true })).toHaveCount(0);
    expect(listRequests).toHaveLength(1);
  });
});

test('TP01 context failures and unresolved states never mount a catalog and can recover through a read retry', async ({ page }) => {
  const api = await installTools(page);
  for (const [state, message] of [['target-selection', 'Choose a workspace to open Tools.'], ['checking-tenant', 'Checking Tools workspace…'], ['provisioning', 'Preparing Tools workspace…']] as const) {
    api.host.state = state;
    await page.goto('/configuration/tools');
    await expect(state === 'checking-tenant' || state === 'provisioning' ? page.getByRole("heading", { name: message, exact: true }) : page.getByText(message, { exact: true })).toBeVisible();
    await expect(page.getByRole('table', { name: 'Tools', exact: true })).toHaveCount(0);
    expect(api.calls.filter(call => call.view !== 'host')).toHaveLength(0);
  }
  api.host.state = 'ready';api.failures.set('host', 503);
  await page.goto('/configuration/tools');
  await expect(page.getByRole('heading', { name: 'Couldn’t verify Tools workspace', exact: true })).toBeVisible();
  api.failures.clear();api.malformed.add('host');
  await page.getByRole('button', { name: 'Retry Tools workspace', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Couldn’t verify Tools workspace', exact: true })).toBeVisible();
  expect(api.calls.filter(call => call.view !== 'host')).toHaveLength(0);
  api.malformed.clear();api.host.permissions.manage = false;
  await page.getByRole('button', { name: 'Retry Tools workspace', exact: true }).click();
  await expect(page.getByRole('table', { name: 'Tools', exact: true }).locator('tbody tr')).toHaveCount(2);
  expect(api.calls.filter(call => call.view !== 'host')).toHaveLength(1);
});

test('TP01 a viewer reads assigned tools without requesting the tenant-global tool catalog', async ({ page }) => {
  const api = await installTools(page);api.host.permissions.manage = false;
  await page.goto('/configuration/tools');
  const table = page.getByRole('table', { name: 'Tools', exact: true });
  await expect(table.locator('tbody tr')).toHaveCount(2);
  await expect(table).toContainText('Search knowledge');await expect(table).toContainText('Search web');
  expect(api.calls.filter(call => call.view === 'tools')).toHaveLength(0);
  expect(api.calls.filter(call => call.view === 'assigned-tools')).toHaveLength(1);
  expect(api.calls.find(call => call.view === 'assigned-tools')!.url.searchParams.get('agent')).toBe('agent-main');
  api.host.mainAgentId = null;
  await page.reload();await expect(page.getByRole('heading', { name: 'No tools yet', exact: true })).toBeVisible();
  expect(api.calls.filter(call => call.view === 'tools')).toHaveLength(0);
  expect(api.calls.filter(call => call.view === 'assigned-tools')).toHaveLength(1);
});

test('TP01 a stale context host response cannot replace the newly selected workspace', async ({ page }) => {
  const api = await installTools(page), entered = toolsDeferred(), pending = toolsDeferred();
  api.host.state = 'verification-error';
  api.beforeRead = async (view, url) => {
    if (view === 'host' && url.searchParams.get('context')?.includes('atlas')) { entered.resolve();await pending.promise; }
  };
  await page.goto('/configuration/agents');
  await page.getByRole('navigation', { name: 'Area pages', exact: true }).getByRole('link', { name: 'Tools', exact: true }).click();
  await entered.promise;
  api.host.state = 'ready';
  await page.getByRole('button', { name: /^Switch scope\. Current:/ }).filter({ visible: true }).click();
  await page.getByRole('combobox', { name: 'Product', exact: true }).click();
  await page.getByRole('option', { name: 'Boreal', exact: true }).click();
  await page.getByRole('button', { name: 'Apply context', exact: true }).click();
  await expect(page.getByRole('table', { name: 'Tools', exact: true }).locator('tbody tr')).toHaveCount(8);
  pending.resolve();
  await expect(page.getByRole('heading', { name: 'Couldn’t verify Tools workspace', exact: true })).toHaveCount(0);
  await expect(page.getByRole('table', { name: 'Tools', exact: true })).toBeVisible();
  expect(api.calls.filter(call => call.view === 'host').at(-1)?.url.searchParams.get('context')).toContain('boreal');
});

test('TP01 native group picker works with the keyboard and remains reachable in wide and narrow layouts', { tag: '@viewport-matrix' }, async ({ page }) => {
  await installTools(page);
  for (const width of viewportWidths([1440, 390])) {
    await page.setViewportSize({ width, height: 960 });
    await page.goto('/configuration/tools');
    const picker = page.getByRole('group', { name: 'Filter tools' }).getByRole('button', { name: /^Group(?:: |$)/ });
    await expect(picker).toBeEnabled();await picker.focus();await page.keyboard.press('Enter');
    const input = page.getByRole('combobox', { name: 'Search groups', exact: true });
    await expect(input).toBeFocused();await input.fill('Communication');
    await page.keyboard.press('ArrowDown');await page.keyboard.press('Enter');
    const table = page.getByRole('table', { name: 'Tools', exact: true });
    await expect(table.locator('tbody tr')).toHaveCount(2);await input.press('Escape');await expect(picker).toBeFocused();
    await expect(table).toContainText('Send email');await expect(table).toContainText('Create support ticket');
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.screenshot({ path:test.info().outputPath(`agentflow-tools-tp01-${width}.png`), fullPage: true });
    await picker.click();await page.keyboard.press('Escape');await expect(picker).toBeFocused();
  }
});

test('TP01 retained MCP and Integration collections distinguish pending, failure, retry, empty and search outcomes', async ({ page }) => {
  const api = await installTools(page);
  for (const [section, label, match, name, rowCount] of [['mcp-servers', 'MCPs', 'repository', 'GitHub', 6], ['integrations', 'Integrations', 'calendar', 'Google Calendar', 8]] as const) {
    const entered = toolsDeferred(), pending = toolsDeferred();
    api.failures.set(section, 503);
    api.beforeRead = async view => { if (view === section) { entered.resolve();await pending.promise; } };
    await page.goto("/configuration/tools");
    await page.getByRole("tab", { name: label, exact: true }).click();
    await entered.promise;
    const table = page.getByRole('table', { name: label, exact: true });
    await expect(table.locator('acorn-loading-indicator')).toBeVisible();
    const search = page.getByRole('searchbox', { name: `Search ${section==='mcp-servers'?label:label.toLowerCase()}`, exact: true });
    await expect(search).toBeEnabled();
    pending.resolve();
    await expect(page.getByRole('heading', { name: `Couldn’t load ${section==='mcp-servers'?label:label.toLowerCase()}`, exact: true })).toBeVisible();
    await page.getByRole('button', { name: 'Retry', exact: true }).click();
    await expect(page.getByRole('heading', { name: `Couldn’t load ${section==='mcp-servers'?label:label.toLowerCase()}`, exact: true })).toBeVisible();
    api.failures.delete(section);api.malformed.add(section);
    await page.getByRole('button', { name: 'Retry', exact: true }).click();
    await expect(page.getByRole('heading', { name: `Couldn’t load ${section==='mcp-servers'?label:label.toLowerCase()}`, exact: true })).toBeVisible();
    api.malformed.delete(section);
    await page.getByRole('button', { name: 'Retry', exact: true }).click();
    await expect(table.locator('tbody tr')).toHaveCount(rowCount);
    await search.fill(`  ${match.toUpperCase()}  `);
    await expect(table.locator('tbody tr')).toHaveCount(1);await expect(table).toContainText(name);
    await search.fill('nothing-matches');
    await expect(page.getByRole('heading', { name: `No matching ${section==='mcp-servers'?label:label.toLowerCase()}`, exact: true })).toBeVisible();
    await page.getByRole('button', { name: 'Clear search', exact: true }).click();
    await expect(search).toHaveValue('');await expect(search).toBeFocused();await expect(table.locator('tbody tr')).toHaveCount(rowCount);
    const saved = api.catalogs[section];api.catalogs[section] = [];
    await page.reload();await expect(page.getByRole('heading', { name: section === 'mcp-servers' ? 'No MCPs yet' : 'No integrations yet', exact: true })).toBeVisible();
    await expect(page.getByRole('alert')).toHaveCount(0);api.catalogs[section] = saved;
  }
});

test('TP01 every retained sortable column drives visible ascending and descending record order', async ({ page }) => {
  await page.setViewportSize({ width: 1600, height: 900 });
  const api = await installTools(page);
  const seed = [
    { id: 'a', name: 'Zulu', description: 'First', enabled: 'Enabled', group: 'Beta', status: 'Active', connection: 'Passed', credentials: 'Saved', installation: 'Installed', tools: 2 },
    { id: 'b', name: 'Alpha', description: 'Second', enabled: 'Disabled', group: 'Zulu', status: 'Disabled', connection: 'Failed', credentials: 'Missing', installation: 'Not installed', tools: 12 },
    { id: 'c', name: 'Mike', description: 'Third', enabled: 'Enabled', group: 'Alpha', status: 'Setup required', connection: 'Not tested', credentials: 'Saved', installation: 'Installed', tools: 8 },
  ];
  const names = { ascending: ['Alpha', 'Mike', 'Zulu'], descending: ['Zulu', 'Mike', 'Alpha'] };
  const cases = [
    { section: 'tools', columns: [
      { label: 'Name', ...names },
      { label: 'Enabled', ascending: ['Alpha', 'Zulu', 'Mike'], descending: ['Mike', 'Zulu', 'Alpha'] },
      { label: 'Group', ascending: ['Mike', 'Zulu', 'Alpha'], descending: ['Alpha', 'Zulu', 'Mike'] },
    ] },
    { section: 'mcp-servers', columns: [
      { label: 'Server', ...names },
      { label: 'Status', ascending: ['Zulu', 'Alpha', 'Mike'], descending: ['Mike', 'Alpha', 'Zulu'] },
      { label: 'Connection test', ascending: ['Alpha', 'Mike', 'Zulu'], descending: ['Zulu', 'Mike', 'Alpha'] },
      { label: 'Tools', ascending: ['Zulu', 'Mike', 'Alpha'], descending: ['Alpha', 'Mike', 'Zulu'] },
    ] },
    { section: 'integrations', columns: [
      { label: 'Integration', ...names },
      { label: 'Installation', ascending: ['Zulu', 'Mike', 'Alpha'], descending: ['Alpha', 'Mike', 'Zulu'] },
      { label: 'Connection test', ascending: ['Alpha', 'Mike', 'Zulu'], descending: ['Zulu', 'Mike', 'Alpha'] },
    ] },
  ] as const;
  for (const entry of cases) {
    api.catalogs[entry.section] = structuredClone(seed);
    const table = await openToolsSection(page, entry.section);
    await expect(table.locator('tbody tr')).toHaveCount(3);
    for (const column of entry.columns) {
      const heading = table.getByRole('columnheader', { name: column.label, exact: true });
      const button = heading.getByRole('button');
      if (await heading.getAttribute('aria-sort') !== 'ascending') await button.click();
      await expect(heading).toHaveAttribute('aria-sort', 'ascending');
      await expect(table.locator('[data-acorn-table-identity] .table-record-name')).toHaveText(column.ascending);
      await button.click();await expect(heading).toHaveAttribute('aria-sort', 'descending');
      await expect(table.locator('[data-acorn-table-identity] .table-record-name')).toHaveText(column.descending);
    }
  }
});
