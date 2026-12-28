import{expect,test}from'@playwright/test';
import{chooseUsageRange,installUsage,openUsage,headline,usageBreakdown,usageDeferred}from'./fixtures/usage';
const families=[{id:'model',label:'By model',title:'Model requests over time',array:'by_model',identity:'Model'},{id:'sub-agent',label:'Sub-agent calls',title:'Sub-agent calls over time',array:'by_sub_agent',identity:'Sub-agent'},{id:'tool',label:'Tool calls',title:'Tool calls over time',array:'by_tool',identity:'Tool'}]as const;
async function openEntities(page:import('@playwright/test').Page){await openUsage(page);await expect(headline(page)).toBeVisible();await page.getByRole('tab',{name:'Usage entities',exact:true}).click();}
type EntityFamily = (typeof families)[number];
type Page = import('@playwright/test').Page;
async function expectContainedTables(panel: import('@playwright/test').Locator) {
  const tables = panel.locator('acorn-data-table acorn-table');
  await expect(tables).toHaveCount(3);
  await expect.poll(() => tables.evaluateAll(ports => ports.every(port =>
    port.getBoundingClientRect().right <= innerWidth &&
    (port.scrollWidth <= port.clientWidth || ['auto', 'scroll'].includes(getComputedStyle(port).overflowX)),
  ))).toBe(true);
}
const entitySection = (page: Page, family: EntityFamily) => page.getByRole('region', { name: family.title, exact: true });
const disclosure = (page: Page, family: EntityFamily) => usageBreakdown(page, family.title);
const dailyCounts = (page: Page, family: EntityFamily) =>
  entitySection(page, family).getByRole('table', { name: family.title, exact: true }).locator('tbody td:last-child');
const openBreakdown = (page: Page, family: EntityFamily) => disclosure(page, family).click();
async function openAllBreakdowns(page: Page) {
  for (const family of families) await openBreakdown(page, family);
}
function rows(kind:string,n:number){return Array.from({length:n},(_,i)=>({provider:'openai',model:`model-${i.toString().padStart(2,'0')}`,sub_agent_name:`agent-${i.toString().padStart(2,'0')}`,tool_name:`tool-${i.toString().padStart(2,'0')}`,requests:n===3?[100,2,10][i]:i+1,calls:n===3?[100,2,10][i]:i+1,total_tokens:100+i,success_rate:90,failed_calls:1,p95_duration_ms:2400,avg_duration_ms:850,avg_reasoning_duration_ms:300,avg_response_duration_ms:900,avg_nested_tool_duration_ms:400,avg_tool_calls_per_call:2.5,last_called_at:'2026-11-18T16:55:00Z'}));}
for(const f of families){
 test(`local/usage.entities.${f.id}.review`,async({page})=>{const api=await installUsage(page);for(const presentation of ['scoped','package']){api.records.host.presentation=presentation;await openEntities(page);await openBreakdown(page,f);const table=page.getByRole('table',{name:f.label,exact:true});await expect(table).toBeVisible();await expect(table.getByRole('row')).toHaveCount(3);await expect(table.getByRole('columnheader',{name:f.identity,exact:true})).toBeVisible();await expect(table.getByRole('button',{name:/^Usage details for /})).toHaveCount(2);await expect(table.getByRole('link')).toHaveCount(0);}});
 test(`local/usage.entities.${f.id}.sort`,async({page})=>{const api=await installUsage(page);Object.assign(api.records.metrics['30d'],{[f.array]:rows(f.id,3).reverse()});await openEntities(page);await openBreakdown(page,f);const table=page.getByRole('table',{name:f.label,exact:true});await expect(table).toBeVisible();const before=api.calls.length;for(const header of await table.getByRole('columnheader').all()){const sort=header.getByRole('button');if(!await sort.count())continue;await sort.click();await page.getByRole('menuitem',{name:'Sort ascending',exact:true}).click();await expect(header).toHaveAttribute('aria-sort','ascending');await sort.click();await page.getByRole('menuitem',{name:'Sort descending',exact:true}).click();await expect(header).toHaveAttribute('aria-sort','descending');await sort.click();await page.getByRole('menuitem',{name:'Clear sorting',exact:true}).click();await expect(header).not.toHaveAttribute('aria-sort',/ascending|descending/);}const label=f.id==='model'?'Requests':'Calls';await table.getByRole('columnheader',{name:label,exact:true}).getByRole('button').click();await page.getByRole('menuitem',{name:'Sort ascending',exact:true}).click();await expect(table.getByRole('row').nth(1)).toContainText(f.id==='model'?'model-01':f.id==='tool'?'tool-01':'agent-01');expect(api.calls).toHaveLength(before);});
 test(`local/usage.entities.${f.id}.page`,async({page})=>{const api=await installUsage(page);for(const n of [20,21,41]){Object.assign(api.records.metrics['30d'],{[f.array]:rows(f.id,n)});await openEntities(page);await openBreakdown(page,f);const section=entitySection(page,f),table=section.getByRole('table',{name:f.label,exact:true});await expect(table.getByRole('row')).toHaveCount(21);if(n===20){await expect(section.getByRole('button',{name:'Next',exact:true})).toHaveCount(0);continue;}const next=section.getByRole('button',{name:'Next',exact:true});await next.click();await expect(table.getByRole('row')).toHaveCount(Math.min(n-20,20)+1);if(n>40)await section.getByRole('button',{name:'Last',exact:true}).click();else await expect(section.getByRole('button',{name:'Last',exact:true})).toBeDisabled();await expect(next).toBeDisabled();await section.getByRole('button',{name:'Previous',exact:true}).click();if(n>40)await section.getByRole('button',{name:'First',exact:true}).click();else await expect(section.getByRole('button',{name:'First',exact:true})).toBeDisabled();await expect(section.getByRole('button',{name:'Previous',exact:true})).toBeDisabled();}api.records.host.presentation='package';await page.reload();await page.getByRole('tab',{name:'Usage entities',exact:true}).click();await openBreakdown(page,f);const section=entitySection(page,f);await expect(section.getByRole('table',{name:f.label,exact:true}).getByRole('row')).toHaveCount(42);await expect(section.getByRole('button',{name:'Next',exact:true})).toHaveCount(0);});
}
test('local/usage.entities.open', async ({ page }) => {
  const api = await installUsage(page);
  await openEntities(page);
  const panel = page.getByRole('tabpanel', { name: 'Usage entities', exact: true });
  for (const family of families) {
    const card = entitySection(page, family);
    await expect(card.getByRole('heading', { name: family.title, exact: true, level: 2 })).toBeVisible();
    await expect(card.getByRole('figure', { name: family.title, exact: true })).toBeVisible();
    await expect(card.getByRole('table', { name: family.label, exact: true })).toBeHidden();
  }
  const modelDisclosure = disclosure(page, families[0]);
  await modelDisclosure.press('Enter');
  await expect(modelDisclosure).toBeFocused();
  await expect(entitySection(page, families[0]).getByRole('table', { name: 'By model', exact: true })).toBeVisible();
  await page.keyboard.press('Tab');
  await expect(panel.getByRole('button', { name: 'Sort by Model', exact: true })).toBeFocused();
  await expect(entitySection(page, families[1]).getByRole('table', { name: 'Sub-agent calls', exact: true })).toBeHidden();
  await modelDisclosure.press('Space');
  await expect(panel.getByRole('table', { name: 'By model', exact: true })).toBeHidden();
  await openBreakdown(page, families[0]);
  await expect(panel.getByText('Breakdown rows may cover less activity than the totals.', { exact: true })).toHaveCount(0);
  const model = panel.getByRole('table', { name: 'By model', exact: true }).getByRole('rowheader', { name: /gpt-test/ });
  await expect(model.locator('acorn-model-chip svg')).toBeVisible();
  const before = api.calls.length;
  await page.getByRole('tab', { name: 'Overview', exact: true }).click();
  await page.getByRole('tab', { name: 'Usage entities', exact: true }).click();
  await expect(panel.getByRole('figure', { name: 'Model requests over time', exact: true })).toBeVisible();
  await expect(panel.getByRole('table', { name: 'By model', exact: true })).toBeHidden();
  expect(api.calls).toHaveLength(before);
});
test('local/usage.tools.metadata-fallback',async({page})=>{const api=await installUsage(page);api.records.host.presentation='package';api.failures.add('tools');await openEntities(page);await openBreakdown(page,families[2]);await expect(page.getByRole('table',{name:'Tool calls',exact:true})).toContainText('lookup');await expect(page.getByRole('alert')).toHaveCount(0);api.failures.clear();await page.reload();await page.getByRole('tab',{name:'Usage entities',exact:true}).click();await openBreakdown(page,families[2]);await expect(page.getByRole('table',{name:'Tool calls',exact:true})).toContainText('Find customer');});
test('local/usage.table.identity',async({page})=>{const api=await installUsage(page);for(const f of families)Object.assign(api.records.metrics['30d'],{[f.array]:[...rows(f.id,1),...rows(f.id,1)]});await openEntities(page);await openAllBreakdowns(page);for(const f of families)await expect(page.getByRole('table',{name:f.label,exact:true}).getByRole('row')).toHaveCount(3);});

test('entity breakdown tables share their report card heading inset on desktop and phone', async ({ page }) => {
  await installUsage(page);
  await openEntities(page);
  await openAllBreakdowns(page);

  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 900 });
    for (const family of families) {
      const table = entitySection(page, family).getByRole('table', { name: family.label, exact: true });
      await expect(table).toBeVisible();
      await expect.poll(() => table.evaluate(element => {
        const card = element.closest('acorn-report-card')!;
        const frame = card.getBoundingClientRect();
        const heading = card.querySelector('h2')!.getBoundingClientRect();
        const viewport = element.closest('acorn-table')!.getBoundingClientRect();
        const inset = heading.left - frame.left;
        return [Math.round(viewport.left - heading.left), Math.round(frame.right - viewport.right - inset)];
      }), `${family.label} at ${width}px`).toEqual([0, 0]);
    }
  }
});

test('entity tables fit the available width and keep secondary metrics reachable', async ({ page }) => {
  await installUsage(page);
  await page.setViewportSize({ width: 1800, height: 1020 });
  await openEntities(page);
  await openAllBreakdowns(page);
  const panel = page.getByRole('tabpanel', { name: 'Usage entities', exact: true });
  const subAgents = panel.getByRole('table', { name: 'Sub-agent calls', exact: true });
  await expect(subAgents.getByRole('columnheader')).toHaveCount(11);
  const sorted = subAgents.getByRole('columnheader', { name: 'Avg nested tools', exact: true });
  await sorted.getByRole('button').press('Enter');
  await page.getByRole('menuitem', { name: 'Sort descending', exact: true }).click();
  await expect(sorted).toHaveAttribute('aria-sort', 'descending');

  for (const width of [1440, 1024, 390, 320]) {
    await page.setViewportSize({ width, height: 1020 });
    await expectContainedTables(panel);
    for (const family of families) {
      const table = panel.getByRole('table', { name: family.label, exact: true });
      await expect(table.getByRole('columnheader', { name: family.identity, exact: true })).toBeVisible();
      await expect(table.getByRole('columnheader', { name: family.id === 'model' ? 'Requests' : 'Calls', exact: true })).toBeVisible();
    }
    await expect(sorted).toBeVisible();
  }

  for (const [name, heading, metric] of [

    ['gpt-test', 'Provider', 'OpenAI'],

    ['researcher', 'Avg reasoning', '300 ms'],
    ['lookup', 'P95 latency', '2.4 s'],
  ]) {
    const trigger = panel.getByRole('row').filter({ hasText: name }).getByRole('button', { name: /^Usage details for / });
    await trigger.press('Enter');
    const dialog = page.getByRole('dialog', { name, exact: true });
    await expect(dialog).toBeVisible();
    await expect(dialog.getByRole('term').getByText(heading, { exact: true })).toBeVisible();
    await expect(dialog.getByRole('definition').getByText(metric, { exact: true })).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
    await expect(trigger).toBeFocused();
  }
});

test('entity names and a sorted timestamp fit a 320px viewport', async ({ page }) => {
  const api = await installUsage(page);
  const metrics = api.records.metrics['30d'] as (typeof api.records.metrics)['30d'] & { by_model: Record<string, unknown>[]; by_sub_agent: Record<string, unknown>[]; by_tool: Record<string, unknown>[] };
  const longName = 'CustomerOnboardingOperations'.repeat(8);
  const longModel = 'model-' + 'unbroken'.repeat(15);
  Object.assign(metrics.by_model[0], { model: longModel, requests: 999_999_999 });
  Object.assign(metrics.by_sub_agent[0], { sub_agent_name: longName, calls: 20_000_001 });
  Object.assign(metrics.by_tool[0], { tool_name: longName, calls: 20_000_001 });
  await page.setViewportSize({ width: 1800, height: 920 });
  await openEntities(page);
  await openAllBreakdowns(page);
  const panel = page.getByRole('tabpanel', { name: 'Usage entities', exact: true });
  const column = panel.getByRole('table', { name: 'Sub-agent calls', exact: true })
    .getByRole('columnheader', { name: 'Last called', exact: true });
  await column.getByRole('button').click();
  await page.getByRole('menuitem', { name: 'Sort ascending', exact: true }).click();
  await page.setViewportSize({ width: 320, height: 900 });
  await expectContainedTables(panel);
  await expect(column).toHaveAttribute('aria-sort', 'ascending');

  const trigger = panel.getByRole('row').filter({ hasText: longModel }).getByRole('button', { name: /^Usage details for / });
  await trigger.press('Space');
  const dialog = page.getByRole('dialog', { name: longModel, exact: true });

  await expect(dialog.getByText('999,999,999', { exact: true })).toBeVisible();
  await dialog.getByRole('button', { name: 'Close dialog', exact: true }).click();
  await expect(trigger).toBeFocused();
});

test('entity trends use chronological daily aggregates and keep all entity rows in the table', async ({ page }) => {
  const api = await installUsage(page);
  const metrics = api.records.metrics['30d'];
  Object.assign(metrics, { by_model: rows('model', 8) });
  metrics.by_day.reverse();
  await page.setViewportSize({ width: 390, height: 844 });
  await openEntities(page);
  const model = families[0];
  const section = entitySection(page, model);
  for (const [family, counts] of [[model, ['720', '480']], [families[1], ['75', '45']], [families[2], ['160', '140']]] as const) {
    const chartData = entitySection(page, family).getByRole('table', { name: family.title, exact: true });
    await expect(chartData.getByRole('rowheader')).toHaveText(['Nov 17, 2026', 'Nov 18, 2026']);
    await expect(dailyCounts(page, family)).toHaveText(counts);
    const figure = entitySection(page, family).getByRole('figure', { name: family.title, exact: true });
    await expect(figure.locator('svg text').filter({ hasText: 'UTC day' }).first()).toBeVisible();
    const tick = figure.locator('svg text').filter({ hasText: 'Nov 18' }).first();
    await expect.poll(async () => {
      const [plot, label] = await Promise.all([figure.boundingBox(), tick.boundingBox({ timeout: 1000 }).catch(() => null)]);
      return Boolean(plot && label && label.y + label.height <= plot.y + plot.height);
    }).toBe(true);
  }
  const trigger = disclosure(page, model);
  await trigger.press('Enter');
  await expect(section.getByRole('table', { name: model.label, exact: true }).getByRole('row')).toHaveCount(9);
  await expect(trigger).toBeFocused();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test('entity cards distinguish zero and unavailable data and identify the previous range during refresh', async ({ page }) => {
  const api = await installUsage(page);
  const pending = usageDeferred();
  api.beforeRead = (view, url) => view === 'metrics' && url.searchParams.get('range') === '7d' ? pending.promise : Promise.resolve();
  const metrics = api.records.metrics['7d'];
  Object.assign(metrics, {
    by_model: rows('model', 1).map(row => ({ ...row, requests: 0 })),
    by_sub_agent: [],
    by_tool: [],
  });
  metrics.totals.sub_agent_calls = 0;
  for (const day of metrics.by_day) {
    day.sub_agent_calls = 0;
    day.tool_calls = null;
  }
  await openEntities(page);
  await chooseUsageRange(page, 'Last 7 days');
  const loading = page.getByRole('status').filter({ hasText: 'Showing the last 30 days while usage data updates…' });
  await expect(loading).toBeVisible();
  pending.resolve();
  await expect(dailyCounts(page, families[0])).toHaveText(['420', '280']);
  await expect(loading).toBeHidden();
  const subAgents = entitySection(page, families[1]);
  await expect(dailyCounts(page, families[1])).toHaveText(['0', '0']);
  const zeroChart = subAgents.getByRole('figure', { name: families[1].title, exact: true });
  for (const count of [0, 1, 2, 3, 4]) {
    await expect(zeroChart.locator('svg text').filter({ hasText: new RegExp(`^(?:${count}){1,2}$`) })).toHaveCount(1);
  }
  await openBreakdown(page, families[1]);
  await expect(subAgents.getByRole('table', { name: families[1].label, exact: true })).toContainText('No sub-agent calls yet.');
  await expect(page.getByText('Daily tool call counts are unavailable.', { exact: true })).toBeVisible();
  await expect(disclosure(page, families[2])).toBeHidden();
  await openBreakdown(page, families[0]);
  await expect(entitySection(page, families[0]).getByRole('table', { name: 'By model', exact: true }).getByRole('cell', { name: '0', exact: true })).toBeVisible();
});



test('entity charts use named series and keep entities outside the top five in the breakdown', async ({ page }) => {
  const api = await installUsage(page);
  const modelNames = [
    'us.anthropic.claude-3-7-sonnet-20250219-v1:0',
    'us.anthropic.claude-sonnet-4-20250514-v1:0',
    'eu.anthropic.claude-sonnet-4-5-20250929-v1:0',
    'us.anthropic.claude-haiku-4-5-20251001-v1:0',
    'us.anthropic.claude-opus-4-1-20250805-v1:0',
  ];
  const modelRows = rows('model', 6).reverse().map((row, index) => ({
    ...row,
    ...(index < modelNames.length ? { provider: 'bedrock', model: modelNames[index] } : {}),
    daily_counts: index === 5 ? null : index === 0 ? { '2026-11-17': row.requests } : { '2026-11-18': row.requests },
  }));
  Object.assign(api.records.metrics['30d'], {
    by_model: modelRows,
    by_sub_agent: [
      { sub_agent_name: 'Research', calls: 5, failed_calls: 0, daily_counts: { '2026-11-17': 5 } },
      { sub_agent_name: 'Triage', calls: 3, failed_calls: 0, daily_counts: { '2026-11-18': 3 } },
    ],
    by_tool: [
      { tool_name: 'lookup', calls: 6, failed_calls: 0, daily_counts: { '2026-11-17': 6 } },
      { tool_name: 'notify', calls: 4, failed_calls: 0, daily_counts: { '2026-11-18': 4 } },
    ],
  });
  api.records.host.presentation = 'package';
  await page.setViewportSize({ width: 390, height: 844 });
  await openEntities(page);

  const modelTitle = 'Requests over time for the top 5 models';
  const values = [

    [modelTitle, modelRows.slice(0, 5).map(row => row.model), ['6', '0', '0', '0', '0'], ['0', '5', '4', '3', '2']],

    [families[1].title, ['Research', 'Triage'], ['5', '0'], ['0', '3']],
    [families[2].title, ['Find customer', 'notify'], ['6', '0'], ['0', '4']],
  ] as const;
  for (const [title, names, first, second] of values) {
    const card = page.getByRole('region', { name: title, exact: true });
    const chartTable = card.getByRole('table', { name: title, exact: true });
    await expect(chartTable.getByRole('columnheader').filter({ hasNotText: /^(Category|Coordinate)$/ })).toHaveText(names);
    for (const [date, counts] of [['Nov 17', first], ['Nov 18', second]] as const) {
      const day = chartTable.getByRole('row').filter({ has: page.getByRole('rowheader', { name: date + ', 2026', exact: true }) });
      await expect(day.getByRole('cell')).toHaveText(counts);
    }
    const figure = card.getByRole('figure', { name: title, exact: true });
    await figure.scrollIntoViewIfNeeded();
    const [start, end, frame] = await Promise.all([
      figure.locator('[data-chart-marker][data-chart-row="0"]').first().boundingBox(),
      figure.locator('[data-chart-marker][data-chart-row="1"]').first().boundingBox(),
      figure.boundingBox(),
    ]);
    expect(start && end && frame).toBeTruthy();
    await page.mouse.move(start!.x + (end!.x - start!.x) / 4, frame!.y + frame!.height / 2);
    const tooltip = card.locator('[data-chart-inspection-tooltip]');
    await expect(tooltip.locator('strong')).toHaveText('Nov 17, 2026');
    await expect(tooltip.locator('.tooltip-name')).toHaveText(names);
    await expect(tooltip.locator('.tooltip-row b')).toHaveText(first);
    const plot = card.locator('.plot-scroll');
    const axis = plot.locator('svg text').filter({ hasText: 'UTC day' }).first();
    await expect.poll(async () => {
      const [frame, label] = await Promise.all([plot.boundingBox(), axis.boundingBox({ timeout: 1000 }).catch(() => null)]);
      return Boolean(frame && label && label.y + label.height <= frame.y + frame.height);
    }).toBe(true);
  }

  const section = page.getByRole('region', { name: modelTitle, exact: true });
  await expect(section.getByRole('heading', { name: modelTitle, exact: true })).toBeVisible();
  const providerLegend = section.getByRole('group', { name: 'Amazon Bedrock', exact: true });
  const modelSwatches = providerLegend.locator('.swatch');
  await expect(modelSwatches).toHaveCount(5);
  const paints = await modelSwatches.evaluateAll(swatches => swatches.map(swatch => ({
    family: (swatch as HTMLElement).style.getPropertyValue('--series-color'),
    stroke: getComputedStyle(swatch).borderBlockStartColor,
  })));
  expect(paints.every(paint => paint.family.includes('--acorn-chart-category-green'))).toBe(true);
  expect(new Set(paints.map(paint => paint.stroke)).size).toBe(5);
  await usageBreakdown(page, modelTitle).press('Enter');
  const table = section.getByRole('table', { name: 'By model', exact: true });
  await expect(table.getByRole('row')).toHaveCount(7);

  const modelButton = table.getByRole('button', { name: 'Usage details for model-00', exact: true });
  await expect(modelButton).toBeVisible();
  const primaryColor = await table.getByRole('cell', { name: '6', exact: true }).first().evaluate(cell => getComputedStyle(cell).color);
  await expect(modelButton.locator('[data-acorn-badge-label]')).toHaveCSS('color', primaryColor);

});

test('sparse all-time entity trends plot idle intervals at zero', async ({ page }) => {
  const api = await installUsage(page);
  const daily_counts = { '2026-09-14': 4, '2026-09-16': 3, '2026-11-17': 4 };
  Object.assign(api.records.metrics.all, {
    by_model: [{ provider: 'anthropic', model: 'claude-sonnet-4', requests: 11, total_tokens: 20, daily_counts }],
    by_day: Object.entries(daily_counts).map(([date, requests]) => ({ date, requests })),
  });
  await openEntities(page);
  await chooseUsageRange(page, 'All time');
  const model = families[0];
  const chart = entitySection(page, model).getByRole('table', { name: model.title, exact: true });

  await expect(chart.getByRole('columnheader', { name: 'Claude Sonnet 4', exact: true })).toBeVisible();

  await expect(chart.getByRole('rowheader')).toHaveText(['Sep 14, 2026', 'Sep 15, 2026', 'Sep 16, 2026', 'Sep 17, 2026', 'Nov 16, 2026', 'Nov 17, 2026']);
  await expect(dailyCounts(page, model)).toHaveText(['4', '0', '3', '0', '0', '4']);
});
