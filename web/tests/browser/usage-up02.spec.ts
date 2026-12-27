import{expect,test}from'@playwright/test';
import { readFile } from 'node:fs/promises';
import{installUsage,openUsage,chooseUsageRange,headline}from'./fixtures/usage';
test.use({locale:'en-US',timezoneId:'America/New_York'});
const request=(page:import('@playwright/test').Page)=>page.getByRole('region',{name:'Request latency',exact:true});
const subagent=(page:import('@playwright/test').Page)=>page.getByRole('region',{name:'Sub-agent latency',exact:true});
async function openLatency(page:import('@playwright/test').Page){await openUsage(page);await expect(headline(page)).toBeVisible();await page.getByRole('tab',{name:'Latency',exact:true}).click();}

test('local/usage.latency.open',async({page})=>{const api=await installUsage(page);await openUsage(page);await chooseUsageRange(page,'Last 7 days');await expect(headline(page).getByText('700',{exact:true})).toBeVisible();const reads=api.calls.length;await page.getByRole('tab',{name:'Latency',exact:true}).click();await expect(request(page)).toBeVisible();await expect(subagent(page)).toBeVisible();await expect(page.getByRole('figure',{name:'Latency over time',exact:true})).toBeVisible();await page.getByRole('tab',{name:'Overview',exact:true}).click();await expect(headline(page).getByText('700',{exact:true})).toBeVisible();expect(api.calls).toHaveLength(reads);});
test('local/usage.latency.request',async({page})=>{const api=await installUsage(page);for(const presentation of ['scoped','package']){api.records.host.presentation=presentation;await openLatency(page);await expect(request(page)).toContainText('Avg request');await expect(request(page)).toContainText('P50 request');await expect(request(page)).toContainText('P95 request');for(const value of ['850 ms','500 ms','2.4 s'])await expect(request(page).getByText(value,{exact:true})).toBeVisible();if(presentation==='package')await expect(request(page).getByText('1.9 s',{exact:true})).toBeVisible();else await expect(request(page).getByText('P95 tool',{exact:true})).toHaveCount(0);}});
test('local/usage.latency.sub-agent',async({page})=>{const api=await installUsage(page);for(const presentation of ['scoped','package']){api.records.host.presentation=presentation;await openLatency(page);for(const value of ['1.8 s','300 ms','900 ms','400 ms'])await expect(subagent(page).getByText(value,{exact:true})).toBeVisible();if(presentation==='scoped')await expect(subagent(page).getByText('2.5',{exact:true})).toBeVisible();else await expect(subagent(page).getByText('Tools/sub-agent',{exact:true})).toHaveCount(0);}});
test('local/usage.latency.inspect', async ({ page }) => {
  await installUsage(page);
  await openLatency(page);
  for (const [section, count] of [['Request latency', 3], ['Sub-agent latency', 5]] as const) {
    const cards = page.getByRole('region', { name: section, exact: true }).locator('acorn-card > acorn-metric-tile');
    await expect(cards).toHaveCount(count);
    await expect(cards.first().locator('[data-acorn-metric-value]')).toHaveCSS('font-size', '24px');
  }
  const card = page.locator('acorn-report-card').filter({ has: page.getByRole('heading', { name: 'Latency over time', exact: true }) });
  const chart = card.getByRole('figure', { name: 'Latency over time', exact: true });
  const chartTable = card.getByRole('table', { name: 'Latency over time', exact: true });
  await expect(chartTable.getByRole('columnheader')).toHaveText(['Category', 'Avg', 'P95']);
  for (const date of ['Nov 17', 'Nov 18']) {
    const tick = chart.locator('svg text').filter({ hasText: date });
    await expect(tick).toBeVisible();
    expect(await tick.evaluate(text => text.firstChild?.textContent)).toBe(date);
  }

  const legend = card.getByRole('group', { name: 'Chart legend' });
  for (const series of ['Avg', 'P95']) {
    await expect(legend.getByText(series, { exact: true })).toBeVisible();
  }
  const markers = legend.locator('.swatch');
  await expect(markers).toHaveCount(2);
  for (const marker of await markers.all()) {
    await expect(marker).toHaveCSS('inline-size', '12px');
    await expect(marker).toHaveCSS('border-block-start-width', '2px');
  }
  await expect(legend.getByRole('button')).toHaveCount(0);

  await chart.focus();
  const readout = card.locator('acorn-chart [aria-live="polite"]');
  await page.keyboard.press('Home');
  await expect(readout).toContainText('Nov 17, 2026. Avg: 800. P95: 2,200');
  await page.keyboard.press('End');
  await expect(readout).toContainText('Nov 18, 2026. Avg: 900. P95: 2,600');
  await page.keyboard.press('Escape');
  await expect(chart).toBeFocused();

  await card.getByText('View breakdown', { exact: true }).click();
  const breakdown = card.getByRole('table', { name: 'Latency over time breakdown', exact: true });
  await expect(breakdown.getByRole('row', { name: 'Nov 17 800 2,200', exact: true })).toBeVisible();
  await expect(breakdown.getByRole('row', { name: 'Nov 18 900 2,600', exact: true })).toBeVisible();
});
test('local/usage.latency.hover-date', async ({ page }, info) => {
  const api = await installUsage(page);
  const [first, last] = api.records.metrics['30d'].by_day;
  api.records.metrics['30d'].by_day = [
    first,
    { ...first, date: '2026-11-18', avg_request_duration_ms: 850, p95_request_duration_ms: 2_400 },
    { ...first, date: '2026-11-19', avg_request_duration_ms: null, p95_request_duration_ms: null },
    { ...last, date: '2026-11-20' },
  ];
  await openLatency(page);
  const card = page.locator('acorn-report-card').filter({ has: page.getByRole('heading', { name: 'Latency over time', exact: true }) });
  const plot = card.getByRole('figure', { name: 'Latency over time', exact: true });
  const tooltip = card.locator('[data-chart-inspection-tooltip]');
  const marker = (series: string, row: number) =>
    plot.locator(`[data-chart-marker][data-chart-series="${series}"][data-chart-row="${row}"]`);
  await plot.scrollIntoViewIfNeeded();
  const firstAvg = await marker('avg', 0).boundingBox();
  const middleAvg = await marker('avg', 1).boundingBox();
  const middleP95 = await marker('p95', 1).boundingBox();
  const lastAvg = await marker('avg', 3).boundingBox();
  if (!firstAvg || !middleAvg || !middleP95 || !lastAvg) throw new Error('Expected visible latency markers.');

  const x = middleAvg.x + middleAvg.width / 2;
  const betweenLines = (middleAvg.y + middleP95.y) / 2;
  await page.mouse.move(x, betweenLines);
  await expect(tooltip).toBeVisible();
  await expect(tooltip.locator('strong')).toHaveText('Nov 18, 2026');
  await expect(tooltip.getByText('850', { exact: true })).toBeVisible();
  await expect(tooltip.getByText('2,400', { exact: true })).toBeVisible();
  const guide = plot.locator('[data-chart-cursor]');
  await expect(guide).toHaveAttribute('x1', (await marker('avg', 1).getAttribute('cx'))!);
  await expect(guide).toHaveAttribute('stroke-dasharray', '3');
  const inspectedAvg = await marker('avg', 1).boundingBox();
  const inspectedP95 = await marker('p95', 1).boundingBox();
  expect(inspectedAvg!.width).toBeGreaterThan(middleAvg.width);
  expect(inspectedP95!.width).toBeGreaterThan(middleP95.width);
  const tooltipPosition = await tooltip.boundingBox();

  const towardAvg = (betweenLines + middleAvg.y) / 2;
  await page.mouse.move(x, towardAvg);
  await expect(tooltip.locator('strong')).toHaveText('Nov 18, 2026');
  await expect(tooltip.getByText('2,400', { exact: true })).toBeVisible();
  expect(await tooltip.boundingBox()).toEqual(tooltipPosition);
  await card.screenshot({ path: info.outputPath('latency-over-time-hover.png') });

  const firstX = firstAvg.x + firstAvg.width / 2;
  await page.mouse.move((firstX + x * 2) / 3, betweenLines);
  await expect(tooltip.locator('strong')).toHaveText('Nov 18, 2026');
  await page.mouse.move((firstX * 2 + x) / 3, betweenLines);
  await expect(tooltip.locator('strong')).toHaveText('Nov 17, 2026');
  await expect(tooltip.getByText('800', { exact: true })).toBeVisible();

  const lastX = lastAvg.x + lastAvg.width / 2;
  await page.mouse.move((x + lastX) / 2, betweenLines);
  await expect(tooltip.locator('strong')).toHaveText('Nov 19, 2026');
  await expect(tooltip.getByText('Missing', { exact: true })).toHaveCount(2);
  await expect(guide).toHaveAttribute('stroke-dasharray', '3');

  await card.getByRole('heading', { name: 'Latency over time', exact: true }).hover();
  await expect(tooltip).toBeHidden();
  await expect(guide).toHaveCount(0);
});
test('local/usage.latency.dense-trend', async ({ page }) => {
  const api = await installUsage(page);
  const demo = JSON.parse(await readFile(new URL('../../public/demo/usage/metrics.json', import.meta.url), 'utf8'));
  api.records.metrics['30d'].by_day = demo.metrics['30d'].by_day;
  await page.setViewportSize({ width: 1440, height: 900 });
  await openLatency(page);

  const chart = page.getByRole('figure', { name: 'Latency over time', exact: true });
  const average = chart.locator('svg [data-chart-line="avg"]');
  const p95 = chart.locator('svg [data-chart-line="p95"]');
  await expect(average).toHaveCSS('stroke-dasharray', 'none');
  await expect(p95).not.toHaveCSS('stroke-dasharray', 'none');
  const averageColor = await average.evaluate(line => getComputedStyle(line).stroke);
  await expect(p95).not.toHaveCSS('stroke', averageColor);

  const legend = page.getByRole('group', { name: 'Chart legend' }).filter({ hasText: 'P95' });
  await legend.locator('[data-series-id="avg"]').press('Tab');
  await expect(legend.locator('[data-series-id="p95"]')).toBeFocused();
  await expect(p95).toHaveAttribute('data-chart-highlighted', '');

  const dates = chart.locator('svg [data-chart-coordinate-axis] text');
  for (const width of [1440, 390, 320]) {
    await page.setViewportSize({ width, height: 900 });
    await expect.poll(() => dates.first().evaluate(tick => tick.firstChild?.textContent)).toBe('Oct 20');
    await expect.poll(() => dates.last().evaluate(tick => tick.firstChild?.textContent)).toBe('Nov 18');
    await expect.poll(() => dates.evaluateAll(ticks => {
      const boxes = ticks.map(tick => tick.getBoundingClientRect());
      return Math.min(...boxes.slice(1).map((box, index) => box.left - boxes[index].right));
    })).toBeGreaterThanOrEqual(8);
  }

  const exactValues = page.getByRole('table', { name: 'Latency over time', exact: true });
  await expect(exactValues.getByRole('row')).toHaveCount(31);
  await expect(exactValues.getByRole('row', { name: /^Oct 21, 2026 / })).toHaveCount(1);
});
test('local/usage.latency.empty',async({page})=>{const api=await installUsage(page);api.records.metrics['30d'].by_day=[];await openLatency(page);await expect(page.getByText('No latency trend yet.',{exact:true})).toBeVisible();await expect(request(page).getByText('850 ms',{exact:true})).toBeVisible();await expect(page.getByRole('figure',{name:'Latency over time',exact:true})).toHaveCount(0);});
test('local/usage.latency.missing-sample',async({page})=>{const api=await installUsage(page);api.records.metrics['30d'].by_day[0].avg_request_duration_ms=null;api.records.metrics['30d'].by_day[0].p95_request_duration_ms=0;await openLatency(page);const table=page.getByRole('table',{name:'Latency over time',exact:true});const first=table.getByRole('row',{name:/Nov 17/});await expect(first.getByRole('cell').nth(0)).toHaveText('Missing');await expect(first.getByRole('cell').nth(1)).toHaveText('0');for(const day of api.records.metrics['30d'].by_day){day.avg_request_duration_ms=null;day.p95_request_duration_ms=null;}await page.reload();await page.getByRole('tab',{name:'Latency',exact:true}).click();await expect(page.getByText('No latency trend yet.',{exact:true})).toBeVisible();});
test('UP02 narrow latency controls retain range and fit',async({page})=>{await installUsage(page);await page.setViewportSize({width:390,height:844});await openLatency(page);await chooseUsageRange(page,'Last 7 days');await expect(request(page)).toBeVisible();await page.getByRole('figure',{name:'Latency over time',exact:true}).scrollIntoViewIfNeeded();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);});
