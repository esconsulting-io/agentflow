import { startupStatus } from "./startup-status";
import {expect,test} from '@playwright/test';
import {installCost,openCost,overview,budgetMetrics,trend,trendCard,trendTable,range,showDailySpend,showCostOverview,showCostSection,showTrendTable,trendMenu,trendMode,selectTrendMode} from './cost-fixture';
import {costDeferred} from '../fixtures/cost-api';

test('local/cost.entry.ready',async({page})=>{
 const api=await installCost(page);await page.goto('/configuration/agents');await page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'Cost',exact:true}).click();
 await expect(overview(page)).toBeVisible();await showCostOverview(page);await expect(page.getByRole('tab',{name:'Overview',exact:true})).toHaveAttribute('aria-selected','true');await expect(page.getByRole('combobox',{name:'Cost period',exact:true})).toHaveText('Last 30 days');
 await expect(page.getByRole('heading',{name:'Cost',exact:true, level: 1})).toHaveCount(1);expect(api.calls.some(c=>c.view==='summary')).toBe(true);
});
test('local/cost.entry.loading',async({page})=>{
 const api=await installCost(page);for(const [state,message]of [['checking','Checking cost workspace…'],['target-selection','Choose a workspace before loading cost.'],['provisioning','Preparing cost workspace…']]as const){api.records.host.state=state;await openCost(page);await expect(state !== 'target-selection' ? page.getByRole("heading", { name: message, exact: true }) : page.getByRole("tabpanel", { name: "Overview" }).getByText(message, { exact: true })).toBeVisible();await expect(page.getByRole('combobox',{name:'Cost period',exact:true})).toHaveCount(0);await expect(overview(page)).toHaveCount(0);}expect(api.calls.some(c=>c.view==='summary')).toBe(false);
 api.records.host.state='verification-error';await page.reload();await expect(page.getByRole('alert')).toContainText('Couldn’t verify workspace access for Cost.');api.records.host.state='ready';await page.getByRole('button',{name:'Retry Cost workspace',exact:true}).click();await expect(overview(page)).toBeVisible();
 api.records.host.enabled=false;await page.reload();await expect(page.getByText('Cost is unavailable in this workspace.',{exact:true}).filter({visible:true}).first()).toBeVisible();await expect(overview(page)).toHaveCount(0);api.records.host.enabled=true;
 api.records.host.state='ready';await page.reload();await expect(overview(page)).toBeVisible();
});
test('local/cost.entry.denied',async({page})=>{
 const api=await installCost(page);for(const permission of [false,null]){api.records.host.canManageTenant=permission;await openCost(page);await expect(page.getByText('Only administrators can view costs here.',{exact:true}).filter({visible:true}).first()).toBeVisible();await expect(overview(page)).toHaveCount(0);}expect(api.calls.some(c=>c.view==='summary')).toBe(false);
});
test('local/cost.review',async({page})=>{
 const api=await installCost(page);await openCost(page);await showCostOverview(page);await expect(overview(page)).toContainText('Total spend');await expect(overview(page).getByText('$84.13',{exact:true})).toBeVisible();await showCostSection(page,'This month');await expect(budgetMetrics(page).getByText('$14.88 of $40.00 remaining',{exact:true})).toBeVisible();await page.getByRole('tab',{name:'Overview',exact:true}).click();await expect(overview(page)).toContainText('Total tokens');await expect(overview(page).getByText('1,600',{exact:true})).toBeVisible();
 api.records.host.presentation='scoped';api.records.host.pooledBudgets=true;await page.getByRole('tab',{name:'Overview',exact:true}).click();await page.reload();await showCostOverview(page);await expect(overview(page)).toContainText('Total cost');await expect(overview(page)).toContainText('Requests');await expect(overview(page)).toContainText('Input tokens');await expect(overview(page)).toContainText('Output tokens');
});
test('local/cost.summary.loading',async({page})=>{
 const api=await installCost(page),hold=costDeferred();api.beforeRead=view=>view==='summary'?hold.promise:Promise.resolve();await page.goto('/configuration/cost');await expect(startupStatus(page)).toBeVisible();await expect(overview(page).getByText('$0',{exact:true})).toHaveCount(0);hold.resolve();await showCostOverview(page);await expect(overview(page).getByText('$84.13',{exact:true})).toBeVisible();
 const report=costDeferred();api.records.host.presentation='scoped';api.beforeRead=view=>view==='reporting'?report.promise:Promise.resolve();await page.reload();await expect(startupStatus(page)).toBeVisible();await expect(page.getByRole('combobox',{name:'Cost period',exact:true})).toHaveCount(0);await expect(overview(page).getByText('$84.13',{exact:true})).toHaveCount(0);report.resolve();await showCostOverview(page);await expect(overview(page).getByText('$84.13',{exact:true})).toBeVisible();
});
test('local/cost.summary.empty',async({page})=>{
 const api=await installCost(page);api.empty();await openCost(page);await showCostOverview(page);await showDailySpend(page);await expect(page.getByText('No cost recorded yet',{exact:true})).toBeVisible();await expect(overview(page).getByText('$0',{exact:true})).toBeVisible();await expect(trendCard(page).getByRole('tab',{name:'Table',exact:true})).toHaveCount(0);await expect(page.getByRole('alert')).toHaveCount(0);
});
test('local/cost.summary.zero',async({page})=>{
 const api=await installCost(page,'XT');api.free();await openCost(page);await showCostOverview(page);await expect(overview(page).getByText('$0',{exact:true})).toBeVisible();await expect(overview(page).getByRole('group',{name:'Requests',exact:true}).locator('[data-acorn-metric-value]')).toHaveText('4');await expect(page.getByText('No cost recorded yet',{exact:true})).toHaveCount(0);await showTrendTable(page);await expect(trendTable(page).getByRole('row',{name:'Apr 14 $0',exact:true})).toBeVisible();
});
test('local/cost.summary.error',async({page})=>{
 const api=await installCost(page);api.failures.set('summary',503);await openCost(page);await expect(page.getByRole('alert')).toContainText('Historical cost summary unavailable.');await expect(page.getByRole('button',{name:'Retry historical summary',exact:true})).toBeVisible();await expect(page.getByText('No cost recorded yet',{exact:true})).toHaveCount(0);await expect(overview(page).getByText('$0',{exact:true})).toHaveCount(0);
});
test('local/cost.summary.retry',async({page})=>{
 const api=await installCost(page);api.failures.set('summary',503);await openCost(page);const retry=page.getByRole('button',{name:'Retry historical summary',exact:true});await expect(retry).toBeVisible();const before=api.calls.filter(c=>c.view==='budget').length;await retry.click();await expect(retry).toBeEnabled();await expect(page.getByRole('alert')).toContainText('Historical cost summary unavailable.');api.failures.clear();api.records.summary.totals.cost_usd=97.25;api.records.summary.totals.cost_usd_exact='97.25';await retry.click();await expect(overview(page).getByText('$97.25',{exact:true})).toBeVisible();expect(api.calls.filter(c=>c.view==='budget').length).toBe(before);
});
test('local/cost.range.change',async({page})=>{
 const api=await installCost(page,'XT');await openCost(page);await showCostOverview(page);await expect(overview(page)).toBeVisible();for(const [label,value,days] of [['Last 7 days','7d',7],['Last 90 days','90d',90],['All time','all',365],['Last 30 days','30d',30]] as const){await range(page,label);await expect.poll(()=>api.calls.filter(c=>c.view==='summary').at(-1)?.url.searchParams.get('range')).toBe(value);await expect.poll(()=>api.calls.filter(c=>c.view==='reporting').at(-1)?.url.searchParams.get('days')).toBe(String(days));await expect(page.getByRole('combobox',{name:'Cost period',exact:true})).toHaveText(label);await expect(page.getByRole('tab',{name:'Overview',exact:true})).toHaveAttribute('aria-selected','true');}
});
test('local/cost.tab.change',async({page})=>{
 const api=await installCost(page);await openCost(page);await showCostOverview(page);await expect(overview(page)).toBeVisible();await range(page,'Last 7 days');await page.getByRole('tab',{name:'Overview',exact:true}).focus();await page.keyboard.press('ArrowRight');await expect(page.getByRole('tab',{name:'Budget',exact:true})).toHaveAttribute('aria-selected','true');await page.keyboard.press('ArrowRight');await expect(page.getByRole('tab',{name:'Breakdown',exact:true})).toHaveAttribute('aria-selected','true');await expect(page.getByRole('tabpanel',{name:'Breakdown',exact:true})).toBeVisible();await page.getByRole('tab',{name:'Overview',exact:true}).click();await showCostOverview(page);await expect(overview(page)).toBeVisible();await expect(page.getByRole('combobox',{name:'Cost period',exact:true})).toHaveText('Last 7 days');expect(api.calls.every(c=>c.method==='GET')).toBe(true);
});
test('local/cost.trend.inspect',async({page})=>{
 await installCost(page);
 await openCost(page);
 await showCostOverview(page);
 await showDailySpend(page);
 const chart = trendCard(page).locator('acorn-chart');
 const announcement = chart.locator('[aria-live="polite"]');
 await expect(chart).toHaveAttribute('data-acorn-chart-ready', '');
 const figure = trend(page);
 await expect(figure).toBeVisible();
 const frame = await figure.boundingBox();
 expect(frame).toBeTruthy();
 await figure.hover({ position: { x: frame!.width / 2, y: frame!.height / 2 } });
 const tooltip = chart.locator('[data-chart-inspection-tooltip]');
 await expect(tooltip.getByText('Apr 13', { exact: true })).toBeVisible();
 await expect(tooltip.getByText('Cost', { exact: true })).toBeVisible();
 await expect(tooltip.getByText('$32', { exact: true })).toBeVisible();
 await trend(page).focus();
 await page.keyboard.press('Home');
 await expect(announcement).toHaveText('Apr 12. Cost: $12.13');
 await page.keyboard.press('End');
 await expect(announcement).toHaveText('Apr 14. Cost: $40');
 await page.keyboard.press('Escape');
 await expect(trend(page)).toBeFocused();
 await expect(page).toHaveURL(/\/configuration\/cost/);
});
test('local/cost.trend.view',async({page})=>{
 const api = await installCost(page);
 await openCost(page);
 const card = trendCard(page);
 const chart = card.locator('acorn-chart');
 const chartTab = card.getByRole('tab', { name: 'Chart', exact: true });
 await expect(chartTab).toHaveAttribute('aria-selected', 'true');
 const viewSwitch = card.getByRole('tablist', { name: 'Report view', exact: true });
 const switchBounds = (await viewSwitch.boundingBox())!;
 const menuBounds = (await trendMenu(page).boundingBox())!;
 expect(switchBounds.height).toBe(menuBounds.height);
 expect(switchBounds.y).toBeCloseTo(menuBounds.y, 0);
 await expect(trendTable(page)).toHaveCount(0);
 await expect(chart).toHaveJSProperty('kind', 'line');
 await expect(chart.locator('[data-series-id]:visible')).toHaveCount(0);

 await chartTab.focus();
 await page.keyboard.press('ArrowRight');
 await expect(card.getByRole('tab', { name: 'Table', exact: true })).toBeFocused();
 await expect(trendTable(page).getByRole('columnheader')).toHaveText(['Date', 'Cost']);
 await expect(trendTable(page).getByRole('row', { name: 'Apr 14 $40', exact: true })).toBeVisible();
 await chartTab.click();

 await trendMenu(page).click();
 await expect(trendMode(page, 'Line')).toHaveAttribute('aria-checked', 'true');
 await trendMode(page, 'Stacked by model').click();
 await expect(chart).toHaveJSProperty('kind', 'bar');
 await expect(chart.locator('[data-series-id]:visible')).toHaveCount(6);
 await showTrendTable(page);
 await expect(trendTable(page).getByRole('columnheader')).toHaveText(['Date', 'synthetic-model-1', 'synthetic-model-3', 'synthetic-model-5', 'synthetic-model-2', 'synthetic-model-4', 'Other']);
 await page.getByRole('tab', { name: 'Breakdown', exact: true }).click();
 await page.getByRole('tab', { name: 'Overview', exact: true }).click();
 await expect(chart).toHaveJSProperty('kind', 'line');
 await expect(chartTab).toHaveAttribute('aria-selected', 'true');

 api.records.host.presentation = 'scoped';
 await page.reload();
 await showDailySpend(page);
 await expect(trend(page)).toBeVisible();
 await expect(trendMenu(page)).toHaveCount(0);
 api.records.summary.by_day[0]!.date = '2025-12-31';
 await range(page, 'All time');
 await expect(page.getByRole('combobox', { name: 'Cost period', exact: true })).toHaveText('All time');
 await expect(card.getByText('All time', { exact: true })).toHaveCount(0);
 await showTrendTable(page);
 await expect(trendTable(page).getByRole('rowheader', { name: 'Dec 31, 2025', exact: true })).toBeVisible();
 await expect(trendTable(page).getByRole('rowheader', { name: 'Apr 14, 2026', exact: true })).toBeVisible();
});
test('local/cost.trend.fallback',async({page})=>{
 const api = await installCost(page);
 api.records.summary.by_day_model = [];
 await openCost(page);
 await selectTrendMode(page, 'Stacked by model');
 await expect(trendCard(page).getByRole('status').filter({ hasText: 'Model detail is unavailable; showing daily totals.' })).toBeVisible();
 await showTrendTable(page);
 await expect(trendCard(page).getByRole('status').filter({ hasText: 'Model detail is unavailable; showing daily totals.' })).toBeVisible();
 await expect(trendTable(page).getByRole('columnheader')).toHaveText(['Date', 'Cost']);
});
test('Daily spend keeps daily totals when model data covers only part of the range', async ({ page }) => {
 const api = await installCost(page);
 api.records.summary.by_day_model = api.records.summary.by_day_model.filter(row => row.date !== '2026-04-14');
 await openCost(page);
 await selectTrendMode(page, 'Stacked by model');
 await showTrendTable(page);
 await expect(trendTable(page).getByRole('row', { name: 'Apr 14 $40', exact: true })).toBeVisible();
});
test('local/cost.summary.partial',async({page})=>{
 const api=await installCost(page);api.records.summary.by_day=[];api.records.summary.by_model=[];api.records.summary.totals.requests=0;await openCost(page);await showCostOverview(page);await showDailySpend(page);await expect(overview(page).getByText('$84.13',{exact:true})).toBeVisible();await expect(page.getByText('Daily cost detail is incomplete.',{exact:true})).toBeVisible();await expect(page.getByText('No cost recorded yet',{exact:true})).toHaveCount(0);
});
test('local/cost.capability.unavailable',async({page})=>{
 const api=await installCost(page),full=[...api.records.host.capabilities];for(const [capability,message] of [['summary','Historical cost summaries are unavailable in this workspace.'],['budget','Budget settings are unavailable in this workspace.'],['enforcement','Budget enforcement details are unavailable in this workspace.']] as const){api.records.host.capabilities=full.filter(c=>c!==capability);const start=api.calls.length;await openCost(page);await showCostOverview(page);if(capability==='budget')await showCostSection(page,'Monthly cap');const surface=page.getByRole('tabpanel',{name:capability==='budget'?'Budget':'Overview',exact:true});await expect(surface.getByText(message,{exact:true})).toBeVisible();await expect(page.getByText('Loading cost summary…',{exact:true})).toHaveCount(0);expect(api.calls.slice(start).some(c=>c.view===capability)).toBe(false);if(capability!=='summary'){await page.getByRole('tab',{name:'Overview',exact:true}).click();await expect(overview(page).getByText('$84.13',{exact:true})).toBeVisible();}}
});
