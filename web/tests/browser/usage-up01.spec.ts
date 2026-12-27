import { startupStatus } from "./startup-status";
import {expect,test} from '@playwright/test';
import {chooseUsageRange,headline,installUsage,openUsage,usageDeferred,usageRange} from './fixtures/usage';
import demoComparisons from '../../public/demo/usage/comparisons.json' with { type: 'json' };
test.use({locale:'en-US',timezoneId:'America/New_York'});

test('local/usage.entry.ready',async({page})=>{
 const api=await installUsage(page);await page.goto('/configuration/agents');await page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'Usage',exact:true}).click();
 await expect(headline(page)).toBeVisible();await expect(usageRange(page)).toHaveText('Last 30 days');await expect(page.getByRole('tab',{name:'Overview',exact:true})).toHaveAttribute('aria-selected','true');
 await chooseUsageRange(page,'Last 7 days');await page.reload();await expect(usageRange(page)).toHaveText('Last 30 days');await expect(headline(page).getByText('1,200',{exact:true})).toBeVisible();expect(api.calls.every(call=>call.method==='GET')).toBe(true);
});
test('local/usage.entry.loading',async({page})=>{
 const api=await installUsage(page),host=usageDeferred();api.beforeRead=view=>view==='host'?host.promise:Promise.resolve();await page.goto('/configuration/usage');await expect(startupStatus(page)).toBeVisible();expect(api.calls.some(c=>c.view==='metrics')).toBe(false);host.resolve();await expect(headline(page)).toBeVisible();
 for(const [state,message]of [['checking','Checking Usage workspace…'],['target-selection','Choose a workspace before loading Usage.'],['provisioning','Preparing Usage workspace…']]as const){api.records.host.state=state;const before=api.calls.length;await page.reload();await expect(state !== 'target-selection' ? page.getByRole("heading", { name: message, exact: true }) : page.getByText(message, { exact: true })).toBeVisible();await expect(usageRange(page)).toHaveCount(0);expect(api.calls.slice(before).some(c=>c.view==='metrics')).toBe(false);}
 api.records.host.state='ready';const metrics=usageDeferred();api.beforeRead=view=>view==='metrics'?metrics.promise:Promise.resolve();await page.reload();await expect(startupStatus(page)).toBeVisible();await expect(usageRange(page)).toHaveCount(0);await expect(headline(page).getByText('0',{exact:true})).toHaveCount(0);metrics.resolve();await expect(usageRange(page)).toBeEnabled();await expect(headline(page).getByText('1,200',{exact:true})).toBeVisible();
});
test('local/usage.entry.denied',async({page})=>{
 const api=await installUsage(page);for(const permission of [false,null]){api.records.host.canManageTenant=permission;await openUsage(page);await expect(page.getByText('Only administrators can view usage here.',{exact:true})).toBeVisible();await expect(headline(page)).toHaveCount(0);await expect(usageRange(page)).toHaveCount(0);}expect(api.calls.some(c=>c.view==='metrics')).toBe(false);
});
test('local/usage.show metrics while comparisons load and discard a comparison for a superseded range',async({page})=>{
 const api=await installUsage(page),releaseFirst=usageDeferred();
 const windows=Object.fromEntries((['7d','30d'] as const).map(range=>{
  const since=api.records.metrics[range].since, comparison=demoComparisons[range].comparison;
  return [range,{range,since,comparison:{...comparison,previous_until:since,
   previous_since:new Date(Date.parse(since)-Number.parseInt(range,10)*86_400_000).toISOString()}}];
 }));
 let numberOfRequests=0;
 let comparisonUnavailable=false;
 await page.route('**/demo/usage/comparisons.json',async route=>{
  const unavailable=comparisonUnavailable;
  if(++numberOfRequests===1)await releaseFirst.promise;
  await route.fulfill(unavailable?{status:404}:{json:windows}).catch(()=>{});
 });
 try {
  await openUsage(page);
  await expect(headline(page).getByText('1,200',{exact:true})).toBeVisible();
  await expect.poll(()=>numberOfRequests).toBe(1);
  await expect(headline(page).locator('[slot=delta]')).toHaveCount(0);
  await expect(usageRange(page)).toBeEnabled();
  await chooseUsageRange(page,'Last 7 days');
  await expect(headline(page).getByText('700',{exact:true})).toBeVisible();
  await expect(headline(page).getByText('+14.8%',{exact:true})).toBeVisible();
  releaseFirst.resolve();
  await expect(headline(page).getByText('+14.3%',{exact:true})).toBeHidden();
  comparisonUnavailable=true;
  await chooseUsageRange(page,'Last 90 days');
  await expect(headline(page).getByText('3,600',{exact:true})).toBeVisible();
  await expect.poll(()=>numberOfRequests).toBe(3);
  await expect(headline(page).locator('[slot=delta]')).toHaveCount(0);
  await expect(usageRange(page)).toBeEnabled();
  await chooseUsageRange(page,'All time');
  await expect(headline(page).getByRole('group', { name: 'Requests', exact: true }).getByText('10,000',{exact:true})).toBeVisible();
  await expect(headline(page).locator('[slot=delta]')).toHaveCount(0);
  expect(numberOfRequests).toBe(3);
 } finally {
  releaseFirst.resolve();
 }
});
test('local/usage.review', async ({ page }) => {
  const api = await installUsage(page);
  const tiles = headline(page).locator('acorn-card > acorn-metric-tile');

  for (const presentation of ['scoped', 'package']) {
    api.records.host.presentation = presentation;
    await openUsage(page);

    await expect(tiles).toHaveCount(4);
    await expect(tiles.getByRole('term')).toHaveText(['Requests', 'Active users', 'Total tokens', 'Success rate']);
    await expect(tiles.getByRole('definition')).toHaveText(['1,200', '12', '10,000', '90.0%']);
    await expect(tiles.getByRole('button', { name: 'Show definition for Requests', exact: true })).toBeVisible();
    await expect(tiles.first().locator('[data-acorn-metric-value]')).toHaveCSS('font-size', '24px');
    await expect(page.getByRole('heading', { name: 'Headline metrics', exact: true })).toHaveCount(0);
    await expect(page.locator('acorn-report-card').getByRole('heading', { name: 'Requests over time', exact: true })).toBeVisible();
  }
});
test('local/usage keeps headline metrics readable with comparisons at responsive widths', async ({ page }) => {
  const api = await installUsage(page);
  api.records.metrics['30d'].since = demoComparisons['30d'].since;

  for (const presentation of ['scoped', 'package']) {
    api.records.host.presentation = presentation;
    await page.setViewportSize({ width: 999, height: 900 });
    await openUsage(page);

    const cards = headline(page).locator('acorn-card');
    await expect(cards.locator('[slot="delta"]')).toHaveCount(4);
    const requests = headline(page).getByRole('group', { name: 'Requests', exact: true });
    await expect(requests.getByText('+14.3%', { exact: true })).toBeVisible();
    await expect(requests.getByRole('img', { name: /^Requests by day/ })).toBeVisible();
    await page.evaluate(() => document.fonts.ready);

    for (const width of [999, 998, 1000, 1024, 1360, 1440, 390]) {
      await page.setViewportSize({ width, height: 900 });
      const wrapped = await cards.locator('dt, [data-acorn-metric-value] bdi, [slot="delta"]').evaluateAll(elements =>
        elements.filter(element => {
          const text = document.createRange();
          text.selectNodeContents(element);
          return new Set(Array.from(text.getClientRects(), rect => rect.top)).size !== 1;
        }).map(element => element.textContent),
      );
      expect(wrapped, `${presentation} metrics at ${width}px`).toEqual([]);
    }
  }
});

test('local/usage.range.change',async({page})=>{
 const api=await installUsage(page);await openUsage(page);await expect(headline(page)).toBeVisible();
 for(const presentation of ['scoped','package']){api.records.host.presentation=presentation;await page.reload();await expect(headline(page)).toBeVisible();for(const tab of ['Overview','Latency','Usage entities','People & agents','Diagnostics']){
  await page.getByRole('tab',{name:tab,exact:true}).click();await expect(page.locator('[data-composition-type="report"]')).toBeVisible();for(const [label,value]of [['Last 7 days','7d'],['Last 90 days','90d'],['All time','all'],['Last 30 days','30d']]){await chooseUsageRange(page,label);await expect.poll(()=>api.calls.some(c=>c.view==='metrics'&&c.range===value)).toBe(true);await expect(usageRange(page)).toBeEnabled();await expect(usageRange(page)).toHaveText(label);await expect(page.getByRole('tab',{name:tab,exact:true})).toHaveAttribute('aria-selected','true');}
 }await page.getByRole('tab',{name:'Overview',exact:true}).click();await chooseUsageRange(page,'Last 7 days');await expect(headline(page).getByText('700',{exact:true})).toBeVisible();
 await page.clock.fastForward(60001);
 const pending=usageDeferred();api.beforeRead=view=>view==='metrics'?pending.promise:Promise.resolve();
 try {
  await chooseUsageRange(page,'Last 90 days');
  const loading = page.getByRole('status').filter({ hasText: 'Showing the last 7 days while usage data updates…' });
  for (const tab of ['Overview', 'Latency', 'Usage entities', 'People & agents', 'Diagnostics', 'Overview']) {
   await page.getByRole('tab', { name: tab, exact: true }).click();
   await expect(loading).toBeVisible();
   await expect(loading.locator('acorn-loading-indicator')).toBeVisible();
   await expect(page.getByRole('tabpanel', { name: tab, exact: true }).locator('acorn-view-result')).toHaveAttribute('aria-busy', 'true');
  }
  await expect(headline(page).getByText('700',{exact:true})).toBeVisible();
  await expect(usageRange(page)).toBeEnabled();
 } finally {pending.resolve();api.beforeRead=async()=>{};}
 await expect(headline(page).getByText('3,600',{exact:true})).toBeVisible();
 await expect(page.getByRole('status').filter({ hasText: 'usage data updates' })).toBeHidden();
 }
 expect(api.calls.every(c=>c.method==='GET')).toBe(true);
});
test('local/usage.range.dismiss',async({page})=>{
 const api=await installUsage(page);await openUsage(page);await expect(headline(page)).toBeVisible();const count=api.calls.length;await usageRange(page).click();await expect(page.getByRole('listbox')).toBeVisible();await page.keyboard.press('Escape');await expect(page.getByRole('listbox')).toHaveCount(0);await expect(usageRange(page)).toBeFocused();await expect(usageRange(page)).toHaveText('Last 30 days');expect(api.calls).toHaveLength(count);
 await usageRange(page).focus();await page.keyboard.press('ArrowDown');await expect(page.getByRole('listbox')).toBeVisible();await page.keyboard.press('Home');await page.keyboard.press('Enter');await expect(usageRange(page)).toHaveText('Last 7 days');await expect(headline(page).getByText('700',{exact:true})).toBeVisible();
});
test('local/usage.overview.open',async({page})=>{
 const api=await installUsage(page);await openUsage(page);await expect(headline(page)).toBeVisible();await chooseUsageRange(page,'Last 7 days');await expect(headline(page).getByText('700',{exact:true})).toBeVisible();const count=api.calls.length;
 for(const tab of ['Latency','Usage entities','People & agents','Diagnostics']){await page.getByRole('tab',{name:tab,exact:true}).click();await expect(page.getByRole('tabpanel',{name:tab,exact:true})).toBeVisible();await page.getByRole('tab',{name:'Overview',exact:true}).click();await expect(headline(page)).toBeVisible();await expect(usageRange(page)).toHaveText('Last 7 days');}
 await page.getByRole('tab',{name:'Overview',exact:true}).focus();await page.keyboard.press('ArrowRight');await expect(page.getByRole('tab',{name:'Latency',exact:true})).toHaveAttribute('aria-selected','true');await page.keyboard.press('Home');await expect(page.getByRole('tab',{name:'Overview',exact:true})).toHaveAttribute('aria-selected','true');expect(api.calls).toHaveLength(count);
});
test('local/usage.requests.inspect', async ({ page }, info) => {
  const api = await installUsage(page);
  const dates = ['Nov 17', 'Nov 18'];
  for (const presentation of ['scoped', 'package']) {
    api.records.host.presentation = presentation;
    await openUsage(page);
    const card = page.locator('acorn-report-card');
    const chart = card.getByRole('figure', { name: 'Requests over time', exact: true });
    const ticks = dates.map(date => chart.locator('svg text').filter({ hasText: date }).first());
    await expect(chart).toBeVisible();
    for (const tick of ticks) await expect(tick).toBeVisible();
    await expect(card.getByRole('group', { name: 'Chart legend' })).toHaveCount(0);
    if (presentation === 'scoped') {
      for (const width of [1440, 390]) {
        await page.setViewportSize({ width, height: 900 });
        for (const [index, tick] of ticks.entries()) {
          const bar = chart.locator(`[data-chart-row="${index}"]`).first();
          await expect.poll(async () => {
            const [mark, label] = await Promise.all([bar.boundingBox(), tick.boundingBox()]);
            return mark && label ? Math.max(Math.abs(mark.width - 40), Math.abs(mark.x + mark.width / 2 - label.x - label.width / 2)) : Infinity;
          }).toBeLessThan(1);
        }
        const firstBar = chart.locator('[data-chart-row="0"]').first();
        await firstBar.hover();
        const arrow = card.locator('.chart-inspection-arrow');
        await expect(arrow).toBeVisible();
        await expect.poll(async () => {
          const [bar, pointer] = await Promise.all([firstBar.boundingBox(), arrow.boundingBox()]);
          if (!bar || !pointer) return Infinity;
          const side = await arrow.getAttribute('data-chart-inspection-side');
          if (side !== 'above' && side !== 'below') return Infinity;
          const tipY = side === 'above' ? pointer.y + pointer.height : pointer.y;
          return Math.max(Math.abs(tipY - bar.y), Math.abs(pointer.x + pointer.width / 2 - bar.x - bar.width / 2));
        }).toBeLessThan(1);
      }
      await expect(card.locator('[data-chart-value-label]')).toHaveCount(0);
      await card.screenshot({ path: info.outputPath('requests-over-time-phone.png') });
      await page.setViewportSize({ width: 1440, height: 900 });
      await card.screenshot({ path: info.outputPath('requests-over-time-desktop.png') });
    } else {
      const firstPoint = chart.locator('[data-chart-marker][data-chart-row="0"], [data-chart-point-row="0"]').first();
      const lastPoint = chart.locator('[data-chart-marker][data-chart-row="1"], [data-chart-point-row="1"]').first();
      await firstPoint.hover();
      const tooltip = card.locator('.tooltip');
      await expect(tooltip.locator('strong')).toHaveText('Nov 17, 2026');
      await expect(tooltip).toContainText('720');
      const [first, last, frame] = await Promise.all([firstPoint.boundingBox(), lastPoint.boundingBox(), chart.boundingBox()]);
      expect(first && last && frame).toBeTruthy();
      await page.mouse.move(first!.x + (last!.x - first!.x) / 4, frame!.y + frame!.height / 2);
      await expect(tooltip).toBeVisible();
      await expect(tooltip.locator('strong')).toHaveText('Nov 17, 2026');
      await expect(tooltip).toContainText('720');
      await expect(chart.locator('[data-chart-cursor]')).toHaveAttribute('stroke-dasharray', '3');
      await card.screenshot({ path: info.outputPath('requests-over-time-hover.png') });
      await page.mouse.move(0, 0);
      await page.screenshot({ path: info.outputPath('usage-overview-desktop.png'), fullPage: true });
      await page.setViewportSize({ width: 390, height: 844 });
      await page.screenshot({ path: info.outputPath('usage-overview-phone.png'), fullPage: true });
      await page.setViewportSize({ width: 1440, height: 900 });
      const requestMetricCard = page.getByRole('group', { name: 'Requests', exact: true });
      const sparkline = requestMetricCard.locator('acorn-chart');
      const sparklineGeometry = await sparkline.evaluate(element => {
        const host = element.getBoundingClientRect();
        const visual = element.shadowRoot?.querySelector('.visual')?.getBoundingClientRect();
        return { host: host.toJSON(), visual: visual?.toJSON() };
      });
      expect(sparklineGeometry.visual).toBeTruthy();
      expect(sparklineGeometry.visual!.height).toBeLessThanOrEqual(sparklineGeometry.host.height + 1);
      const metricCardBounds = await requestMetricCard.boundingBox();
      expect(metricCardBounds).toBeTruthy();
      expect(sparklineGeometry.host.bottom).toBeLessThanOrEqual(metricCardBounds!.y + metricCardBounds!.height + 1);
    }
    await expect(page.getByRole('table', { name: 'Requests over time', exact: true }).getByRole('row', { name: presentation === 'scoped' ? 'Nov 17 720' : 'Nov 17, 2026 720', exact: true })).toHaveCount(1);
    await chart.focus();
    await page.keyboard.press('Home');
    const inspection = card.locator('acorn-chart [aria-live="polite"]');
    const inspectionDate = (day: number) => `Nov ${day}${presentation === 'scoped' ? '' : ', 2026'}`;
    await expect(inspection).toContainText(`${inspectionDate(17)}. Requests: 720`);
    await page.keyboard.press('End');
    await expect(inspection).toContainText(`${inspectionDate(18)}. Requests: 480`);
    await page.keyboard.press('Escape');
    await expect(chart).toBeFocused();
    await card.getByRole('tab', { name: 'Table', exact: true }).click();
    const table = card.getByRole('table', { name: 'Requests over time breakdown', exact: true });
    await expect(table.getByRole('row', { name: 'Nov 17 720', exact: true })).toBeVisible();
    await expect(table.getByRole('row', { name: 'Nov 18 480', exact: true })).toBeVisible();
    await expect(page).toHaveURL(/\/configuration\/usage/);
  }
});
test('Requests chart card retains paginated drilldown across chart views', async ({ page }, info) => {
  const api = await installUsage(page);
  const metrics = api.records.metrics['30d'];
  const seed = metrics.by_day[0]!;
  metrics.by_day = Array.from({ length: 7 }, (_, index) => ({
    ...seed, date: `2026-11-${17 + index}`, requests: 100 + index,
  }));
  await openUsage(page);
  const card = page.locator('acorn-report-card').filter({ has: page.getByRole('heading', { name: 'Requests over time', exact: true }) });
  const chart = card.locator('acorn-chart');
  const actions = card.getByRole('button', { name: 'Actions for Requests over time' });
  const table = card.getByRole('table', { name: 'Requests over time breakdown' });
  const pagination = card.getByRole('navigation', { name: 'Requests over time breakdown pages' });
  await expect(chart).toHaveAttribute('data-acorn-chart-ready', '');
  const headingEdge = (await card.getByRole('heading', { name: 'Requests over time' }).boundingBox())!.x;
  await expect.poll(() => chart.evaluate(node => node.getBoundingClientRect().height)).toBe(250);
  await card.getByRole('tab', { name: 'Chart', exact: true }).press('ArrowRight');
  await expect(chart).toBeHidden();
  const dateHeader = table.getByRole('columnheader', { name: 'Date' });
  await expect(dateHeader).toBeVisible();
  await expect(dateHeader).toHaveCSS('padding-inline-start', '0px');
  expect(Math.abs((await dateHeader.boundingBox())!.x - headingEdge)).toBeLessThan(2);
  await expect(table.locator('tbody tr')).toHaveCount(5);
  await expect(pagination.getByText('Page 1 of 2')).toBeHidden();
  await pagination.getByRole('button', { name: 'Page 2' }).click();
  await expect(table.locator('tbody tr')).toHaveCount(2);
  await expect(pagination.getByRole('button', { name: 'Page 2' })).toHaveAttribute('aria-current', 'page');

  await actions.click();
  await card.getByRole('menuitemradio', { name: '400 px', exact: true }).click();
  await card.getByRole('tab', { name: 'Chart', exact: true }).click();
  await expect.poll(() => chart.evaluate(node => node.getBoundingClientRect().height)).toBe(400);
  await actions.click();
  await card.getByRole('menuitemradio', { name: 'Always visible', exact: true }).click();
  await expect(chart).toBeVisible();
  await expect(table.locator('tbody tr')).toHaveCount(2);

  const settings = card.getByRole('menuitem', { name: 'Table pagination', exact: true });
  const paginationMenu = card.getByRole('menu', { name: 'Table pagination', exact: true });
  await actions.click();
  await settings.click();
  await paginationMenu.press('Home');
  await paginationMenu.press('ArrowDown');
  const threeRows = paginationMenu.getByRole('menuitemradio', { name: '3 rows per page', exact: true });
  await expect(paginationMenu).toHaveAttribute('aria-activedescendant', (await threeRows.getAttribute('id'))!);
  await paginationMenu.press('Enter');
  await expect(table.locator('tbody tr')).toHaveCount(3);
  await actions.click();
  await settings.click();
  await paginationMenu.press('Home');
  const hidePagination = paginationMenu.getByRole('menuitem', { name: 'Hide pagination', exact: true });
  await expect(paginationMenu).toHaveAttribute('aria-activedescendant', (await hidePagination.getAttribute('id'))!);
  await paginationMenu.press('Enter');
  await expect(pagination).toBeHidden();
  await expect(table.locator('tbody tr')).toHaveCount(7);

  await page.setViewportSize({ width: 390, height: 844 });
  await expect(card).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await card.screenshot({ path: info.outputPath('usage-chart-card.png') });
});
test('UP01 responsive native controls and navigation baseline',{ tag: '@responsive-only' }, async({page})=>{
 await installUsage(page);await page.setViewportSize({width:390,height:844});await openUsage(page);await expect(headline(page)).toBeVisible();await chooseUsageRange(page,'Last 7 days');await expect(headline(page).getByText('700',{exact:true})).toBeVisible();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
 const enlarged=await page.addStyleTag({content:'html{font-size:200%}'});await chooseUsageRange(page,'Last 90 days');await expect(headline(page).getByText('3,600',{exact:true})).toBeVisible();expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);await enlarged.evaluate(node=>(node as ChildNode).remove());
 await page.getByRole('button',{name:'Open navigation',exact:true}).click();await page.getByRole('dialog').getByRole('link',{name:'Agents',exact:true}).click();await expect(page.getByRole('heading',{name:'Agents',exact:true, level: 1})).toBeVisible();
});
