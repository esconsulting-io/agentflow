import { readFile } from 'node:fs/promises';
import { expect, test, type Locator, type Page } from '@playwright/test';
import { savedChatId, sdkChatApi } from '../fixtures/sdk-chat-api';
import { connectLiveChat, waitForChatComposer } from './chat-live-fixture';

test.use({ acceptDownloads: true });

const rows = [
  { region: 'North', revenue: 140, volume: 20, accounts: 7 },
  { region: 'South', revenue: 180, volume: 30, accounts: 9 },
];
const dataset = {
  columns: [{ name: 'region' }, ...['revenue', 'volume', 'accounts'].map(name => ({ name, type_family: 'numeric' }))],
  rows, total_rows: 5, truncated: true,
  note: 'Revenue reflects closed invoices.',
};
const categorical = { label_key: 'region', series: [{ key: 'revenue', label: 'Revenue' }] };
const numeric = { ...categorical, label_key: 'volume' };

const artifacts = [
  { type: 'line_chart', title: 'Revenue line', plot: 'line', content: categorical },
  { type: 'bar_chart', title: 'Revenue bars', plot: 'bar', content: categorical },
  { type: 'donut_chart', title: 'Revenue share', plot: 'donut', content: categorical },
  { type: 'scatter_chart', title: 'Revenue and volume', plot: 'scatter', content: numeric },
  { type: 'bubble_chart', title: 'Revenue bubble size', plot: 'bubble', content: { ...numeric, size_key: 'accounts' } },
  { type: 'heatmap_chart', title: 'Revenue intensity', plot: 'heatmap', content: categorical },
  { type: 'table', title: 'Revenue records', content: { columns: [{ key: 'region', label: 'Region' }, { key: 'revenue', label: 'Revenue', format: 'number' }] } },
  { type: 'metric', title: 'Revenue metric', content: { label: 'Total regional revenue', aggregate: 'sum', field: 'revenue', format: 'number' } },
  { type: 'waterfall_chart', title: 'Revenue bridge', plot: 'waterfall', content: {
    label_key: 'region', value_key: 'revenue', baseline: 100, baseline_label: 'Opening revenue', total_label: 'Closing revenue',
    dataset: { ...dataset, rows: [rows[0], { ...rows[1], revenue: -180 }] },
  } },
  { type: 'beeswarm_chart', title: 'Regional revenue distribution', plot: 'beeswarm', content: {
    label_key: 'region', value_key: 'revenue', x_label: 'Revenue',
  } },
];

function fixture(items: readonly { type: string; title: string; content: Record<string, unknown>; streamStatus?: string; markerStatus?: string }[]) {
  const wire = sdkChatApi();
  const markers = items.map(({ title, type, content, streamStatus = 'complete', markerStatus = streamStatus }, index) => {
    const id = 'saved-dataset-' + index;
    wire.artifacts.set(id, {
      id, conversation_id: savedChatId, artifact_type: type, content: { title, dataset, ...content },
      state: { stream_status: streamStatus },
    });
    return `<artifact-marker id="${id}" type="${type}" title="${title}" stream_status="${markerStatus}" />`;
  });
  wire.messages.set(savedChatId, [
    { id: 'request', role: 'user', content: 'Summarize regional revenue.' },
    { id: 'response', role: 'assistant', content: markers.join('\n') },
  ]);
  return wire;
}

function opener(page: Page, title: string) {
  return page.getByRole('button', { name: 'Open ' + title, exact: true });
}

async function openDataset(page: Page, title: string) {
  await opener(page, title).press('Enter');
  return page.locator('acorn-panel[data-acorn-chat-artifact]').filter({ visible: true });
}

async function closeDataset(page: Page, title: string, failed = false) {
  await page.getByRole('button', { name: 'Close artifact', exact: true }).press('Enter');
  if (failed) await expect(opener(page, title)).toBeDisabled();
  else await expect(opener(page, title)).toBeFocused();
}

async function expectSingleChartToolbar(report: Locator) {
  await expect(report).toHaveCSS('border-top-width', '0px');
  await expect(report).toHaveCSS('box-shadow', 'none');
  await expect(report.locator('[data-acorn-dataset-count]')).toBeHidden();
  const names = ['Chart controls', 'View data', 'Expand chart'];
  const centers = await Promise.all(names.map(async name => {
    const button = report.getByRole('button', { name, exact: true });
    await expect(button).toBeVisible();
    await expect(button.locator('..')).toHaveAttribute('size', 'icon-sm');
    const box = (await button.boundingBox())!;
    return box.y + box.height / 2;
  }));
  expect(Math.max(...centers) - Math.min(...centers)).toBeLessThanOrEqual(1);
  await expect(report.getByRole('button', { name: 'Zoom in', exact: true })).toHaveCount(0);
  await expect(report.getByRole('button', { name: 'Expand chart', exact: true }).locator('[data-acorn-button-icon]'))
    .toHaveAttribute('data-acorn-icon', 'arrows-maximize');
}

test('live Chat routes all ten saved dataset kinds through the Acorn companion', async ({ context, page }) => {
  const wire = fixture(artifacts);
  const errors: string[] = [];
  page.on('pageerror', error => errors.push(error.message));
  const { close } = await connectLiveChat(context, page, wire);
  try {
    for (const { title, type, plot } of artifacts) {
      const viewer = await openDataset(page, title);
      const exportData = viewer.locator('[slot="actions"]').getByRole('button', { name: plot ? 'Export chart or data' : 'Export data', exact: true });
      await expect(exportData).toBeEnabled();
      if (plot) {
        const report = viewer.locator('acorn-report-card[variant="chart"]');
        await expect(report.locator('acorn-chart')).toHaveAttribute('kind', plot);
        await expect(report.getByLabel('Truncated: 2 of 5 rows kept')).toBeVisible();
        await expect(report.getByRole('heading', { name: title, exact: true })).toHaveCount(0);
        await expect(page.getByRole('heading', { name: title, exact: true })).toHaveCount(1);
        await expect(viewer.getByRole('button', { name: 'Chart downloads', exact: true })).toHaveCount(0);
        await expect(viewer.locator('[data-chart-plot] svg').first()).toBeVisible();
        if (plot === 'line') await expectSingleChartToolbar(report);
        if (plot === 'donut' || plot === 'heatmap')
          await expect(report.getByRole('button', { name: 'Chart controls', exact: true })).toBeHidden();
        if (plot === 'donut') {
          const legend = report.getByRole('group', { name: 'Chart legend' });
          const north = legend.getByRole('button', { name: 'North', exact: true });
          await north.click();
          await legend.getByRole('button', { name: 'South', exact: true }).click();
          await expect(report.getByRole('heading', { name: 'No slices selected.', exact: true })).toBeVisible();
          await exportData.press('Enter');
          const chartPng = page.getByRole('menuitem', { name: 'Download chart PNG', exact: true });
          await expect(chartPng).toBeDisabled();
          await expect(page.getByRole('menuitem', { name: 'Download CSV', exact: true })).toBeEnabled();
          await page.keyboard.press('Escape');
          await north.click();
          await expect(report.locator('[data-chart-plot] svg').first()).toBeVisible();
          await exportData.press('Enter');
          await expect(chartPng).toBeEnabled();
          await page.keyboard.press('Escape');
        }
        if (plot === 'waterfall' || plot === 'beeswarm') {
          const pending = page.waitForEvent('download');
          await exportData.press('Enter');
          await page.getByRole('menuitem', { name: 'Download CSV', exact: true }).click();
          const download = await pending;
          expect(download.suggestedFilename()).toBe(title + '.csv');
          const csv = await readFile(await download.path(), 'utf8');
          expect(csv.trim().split(/\r?\n/)).toEqual([
            'region,revenue,volume,accounts', 'North,140,20,7', plot === 'waterfall' ? 'South,-180,30,9' : 'South,180,30,9',
          ]);
        }
      } else if (type === 'table') {
        await expect(viewer.locator('acorn-table-reader').getByRole('rowheader', { name: 'North' })).toBeVisible();
      } else {
        await expect(viewer.getByText('Total regional revenue', { exact: true })).toBeVisible();
        await expect(viewer.getByText('320', { exact: true })).toBeVisible();
      }
      await closeDataset(page, title);
    }
    expect(wire.calls.some(call => call.path === '/api/v1/artifacts/types')).toBe(false);
    expect(errors).toEqual([]);
  } finally { await close(); }
});

test('dataset inspection and exports work from the narrow Chat companion', async ({ context, page }, info) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const lineArtifact = artifacts[0]!;
  const chartRows = [
    ...rows,
    { region: 'East', revenue: 120, volume: 18, accounts: 5 },
    { region: 'West', revenue: 160, volume: 24, accounts: 8 },
  ];
  const wire = fixture([
    { ...lineArtifact, content: { ...lineArtifact.content, dataset: { ...dataset, rows: chartRows } } },
    artifacts[6]!,
  ]);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const line = await openDataset(page, 'Revenue line');
    await expectSingleChartToolbar(line.locator('acorn-report-card'));
    const controls = line.getByRole('button', { name: 'Chart controls', exact: true });
    const menu = line.getByRole('menu', { name: 'Chart controls', exact: true });
    await controls.press('Enter');
    await expect(menu.getByRole('menuitem', { name: 'Zoom out', exact: true })).toBeVisible();
    await expect(menu.getByRole('menuitemradio', { name: 'Selection zoom', checked: true }).locator('[data-acorn-icon="zoom-in-area"]'))
      .toBeVisible();
    await menu.getByRole('menuitem', { name: 'Zoom in', exact: true }).click();
    await expect(controls).toBeFocused();
    await controls.press('Enter');
    await menu.getByRole('menuitem', { name: 'Reset zoom', exact: true }).click();
    await controls.press('Enter');
    await menu.getByRole('menuitemradio', { name: 'Panning', exact: true }).click();
    await expect(line.locator('[data-chart-plot]')).toHaveAttribute('data-chart-gesture', 'pan');
    await controls.press('Enter');
    await expect(menu.getByRole('menuitemradio', { name: 'Panning', checked: true })).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(menu).toBeHidden();
    await expect(controls).toBeFocused();
    await line.getByRole('button', { name: 'View data', exact: true }).click();
    await expect(line.getByRole('table').getByText('South', { exact: true })).toBeVisible();
    await line.getByRole('button', { name: 'View data', exact: true }).click();
    await page.screenshot({ path: info.outputPath('saved-chart-report.png') });
    const chartExport = line.locator('[slot="actions"]').getByRole('button', { name: 'Export chart or data', exact: true });
    for (const [label, format] of [['Download chart SVG', 'svg'], ['Download chart PNG', 'png'], ['Download plotted data CSV', 'csv']]) {
      const pending = page.waitForEvent('download');
      await chartExport.press('Enter');
      await page.getByRole('menuitem', { name: label, exact: true }).click();
      const download = await pending;
      expect(download.suggestedFilename()).toBe('Revenue line.' + format);
      const bytes = await readFile(await download.path());
      if (format === 'svg') expect(bytes.toString()).toContain('<svg');
      if (format === 'png') expect(bytes.subarray(0, 8)).toEqual(Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]));
      if (format === 'csv') {
        expect(bytes.toString()).toContain('South');
        expect(bytes.toString()).not.toContain('accounts');
      }
    }
    const expand = line.getByRole('button', { name: 'Expand chart' });
    await expand.press('Enter');
    const dialog = page.getByRole('dialog', { name: 'Revenue line', exact: true });
    await expect(dialog.locator('[data-chart-plot] svg').first()).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
    await expect(expand).toBeFocused();
    await closeDataset(page, 'Revenue line');

    const table = await openDataset(page, 'Revenue records');
    await expect(table.getByText('2 rows', { exact: true })).toBeVisible();
    await expect(table.getByRole('columnheader', { name: 'Volume' })).toBeHidden();
    await expect(table.getByLabel('Truncated: 2 of 5 rows kept')).toBeVisible();
    await table.getByRole('searchbox', { name: 'Search Revenue records' }).fill('North');
    await expect(table.getByRole('rowheader', { name: 'South' })).toBeHidden();
    const exportData = table.locator('[slot="actions"]').getByRole('button', { name: 'Export data' });
    for (const format of ['CSV', 'XLSX']) {
      const pending = page.waitForEvent('download');
      await exportData.press('Enter');
      await page.getByRole('menuitem', { name: 'Download ' + format, exact: true }).click();
      const download = await pending;
      expect(download.suggestedFilename()).toBe('Revenue records.' + format.toLowerCase());
      const bytes = await readFile(await download.path());
      if (format === 'CSV') {
        expect(bytes.toString().trim().split(/\r?\n/)).toEqual(['region,revenue,volume,accounts', 'North,140,20,7', 'South,180,30,9']);
      } else {
        expect(bytes.subarray(0, 4)).toEqual(Buffer.from([0x50, 0x4b, 3, 4]));
        expect(bytes.includes(Buffer.from('xl/worksheets/sheet1.xml'))).toBe(true);
      }
    }
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(391);
    expect(wire.calls.some(call => call.path.includes('/download'))).toBe(false);
  } finally { await close(); }
});

test('datasets distinguish loading, failed generation, and invalid saved data', async ({ context, page }) => {
  const wire = fixture([
    { type: 'line_chart', title: 'Saving revenue', content: {}, streamStatus: 'in_progress' },
    { type: 'metric', title: 'Failed revenue', content: { aggregate: 'count' }, streamStatus: 'error', markerStatus: 'complete' },
    { type: 'table', title: 'Invalid revenue', content: { dataset: null } },
    { type: 'table', title: 'Empty revenue', content: { dataset: { ...dataset, rows: [], total_rows: 0, truncated: false } } },
  ]);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    for (const [title, status] of [
      ['Saving revenue', 'Loading artifact'],
      ['Failed revenue', 'Generation failed.'],
      ['Invalid revenue', 'View unavailable'],
      ['Empty revenue', 'No data'],
    ]) {
      const viewer = await openDataset(page, title!);
      if (title === 'Saving revenue') await expect(viewer.getByRole('status', { name: status })).toBeVisible();
      else await expect(viewer.getByText(status!, { exact: true })).toBeVisible();
      const exportData = viewer.locator('[slot="actions"]').getByRole('button', { name: 'Export data' });
      await expect(exportData).toBeHidden();
      await closeDataset(page, title!, title === 'Failed revenue');
    }
  } finally { await close(); }
});

for (const mode of ['split', 'carousel', 'gallery']) {
  test('grouped artifacts in ' + mode + ' retain their layout after reload', async ({ context, page }) => {
    const items = artifacts.slice(0, mode === 'split' ? 2 : 3);
    const wire = fixture(items);
    for (const item of items) wire.artifactTypes.set(item.type, 'inline');
    const message = wire.messages.get(savedChatId)![1]!;
    message.content = `<${mode}>\n${message.content}\n</${mode}>`;
    const { close } = await connectLiveChat(context, page, wire);
    try {
      for (const mobile of [false, true]) {
        if (mobile) {
          await page.setViewportSize({ width: 390, height: 844 });
          await page.reload();
        }
        await waitForChatComposer(page);
        const group = page.locator('acorn-content-group[presentation=' + mode + ']');
        await expect(group, mobile ? 'Mobile reload' : 'Desktop open').toBeVisible();
        await expect(page.getByText(/<\/?(carousel|gallery|split)>/)).toHaveCount(0);
        await expect(group.locator('[data-acorn-chat-inline-media]')).toHaveCount(items.length);
        const next = group.getByRole('button', { name: 'Next item' });
        if (mode === 'split') {
          const figures = group.getByRole('figure');
          await expect(figures).toHaveCount(2);
          await expect.poll(() => figures.evaluateAll(nodes =>
            nodes[0]!.getBoundingClientRect().left === nodes[1]!.getBoundingClientRect().left,
          )).toBe(mobile);
          await expect(next).toBeHidden();
        } else {
          if (mobile) await group.locator('[data-acorn-content-group-viewport]').press('ArrowRight');
          else await next.click();
          await expect(group.getByRole('button', { name: 'Previous item' })).toBeEnabled();
        }
      }
    } finally {
      await close();
    }
  });
}

test('saved placement overrides catalog defaults without moving readers between chat and panel', async ({ context, page }) => {
  const wire = fixture([artifacts[0]!, artifacts[6]!]);
  wire.artifactTypes.set('line_chart', 'inline');
  wire.artifactTypes.set('table', 'panel');
  const response = wire.messages.get(savedChatId)![1]!;
  response.content = [
    '<artifact-marker type="line_chart" id="saved-dataset-0" stream_status="complete" has_renderable_payload="true" display_mode="panel" />',
    '<artifact-marker type="table" id="saved-dataset-1" stream_status="complete" has_renderable_payload="true" display_mode="inline" />',
  ].join('\n');
  response.artifact_refs = [
    { artifact_id: 'saved-dataset-0', artifact_type: 'line_chart', title: 'Revenue line' },
    { artifact_id: 'saved-dataset-1', artifact_type: 'table', title: 'Revenue records' },
  ];
  const { close } = await connectLiveChat(context, page, wire);
  try {
    await waitForChatComposer(page);
    const inline = page.locator('[data-acorn-chat-inline-media]');
    await expect(inline.getByText('North').first()).toBeVisible();
    await expect(inline.getByRole('button', { name: 'Open in side panel' })).toHaveCount(0);
    await inline.getByRole('button', { name: 'Expand table' }).click();
    await expect(page.getByRole('dialog').getByText('South').first()).toBeVisible();
    await page.keyboard.press('Escape');
    const panel = await openDataset(page, 'Revenue line');
    await expect(panel.locator('acorn-chart').first()).toBeVisible();
    await expect(panel.getByRole('button', { name: 'Show in chat' })).toHaveCount(0);
    await closeDataset(page, 'Revenue line');
    await page.reload();
    await expect(opener(page, 'Revenue line')).toBeVisible();
    await expect(inline.getByRole('button', { name: 'Expand table' })).toBeVisible();
  } finally {
    await close();
  }
});

test('narrow report tables keep every field reachable by scrolling', async ({ context, page }) => {
  const columns = Object.keys(rows[0]).map(key => ({ key, label: key }));
  const wire = fixture([{ type: 'table', title: 'Revenue records', content: { columns } }]);
  const { close } = await connectLiveChat(context, page, wire);
  try {
    const viewer = await openDataset(page, 'Revenue records');
    const reader = viewer.locator('acorn-table-reader');
    await expect(reader.getByRole('rowheader', { name: 'North' })).toBeVisible();
    // Move the same reader under the report policy before narrowing the viewport.
    await reader.evaluate(element => {
      const report = document.createElement('div');
      report.dataset.acornReportWorkflow = '';
      element.before(report);
      report.append(element);
    });
    await page.setViewportSize({ width: 360, height: 800 });
    const port = reader.locator('acorn-table');
    await expect(port).toHaveAttribute('data-acorn-table-scroll-fades', /right/);
    await expect(viewer.getByRole('button', { name: /^Show all columns/ })).toHaveCount(0);
    await port.evaluate(element => { element.scrollLeft = element.scrollWidth; });
    await expect(port).toHaveAttribute('data-acorn-table-scroll-fades', /left/);
    await expect(reader.getByRole('columnheader', { name: 'accounts' })).toBeInViewport();
  } finally { await close(); }
});
