import {expect,test} from '@playwright/test';
import {installCaps,budget,cap,save,edit,openBudget,openEditor} from './cost-cap-fixture';
import {range,selectTrendMode,showDailySpend,showCostOverview,showTrendTable,trendTable,budgetMetrics} from './cost-fixture';
import {costDeferred} from '../fixtures/cost-api';
import { clickSettledClose } from './drawer-actions';

test('Cost Overview and Budget show their calendar-month and selected-range metrics on separate tabs', async ({ page }) => {
 await page.setViewportSize({ width: 1600, height: 1100 });
 const api = await installCaps(page);
 api.records.summary.by_day.reverse();
 await page.goto('/configuration/cost');
 const panel = page.getByRole('tabpanel', { name: 'Overview' });
 const selected = panel.getByRole('region', { name: 'Spend overview' });
 const daily = panel.getByRole('region', { name: 'Daily spend' });
 const chart = daily.getByRole('figure', { name: 'Daily cost trend' });
 await expect(selected.getByText('$84.13', { exact: true })).toBeVisible();
 await expect(selected).toHaveJSProperty('localName', 'section');
 await expect(selected.getByRole('heading', { name: 'Selected range totals', exact: true })).toBeVisible();
 const selectedTotals = selected.locator('acorn-metric-grid');
 const dailySpendSparkline = selectedTotals.getByRole('img', { name: /^Total spend by day\b/ });
 await expect(selectedTotals).toHaveAttribute('presentation', 'responsive');
 await expect(dailySpendSparkline).toBeVisible();
 await expect(page.getByRole('combobox', { name: 'Cost period', exact: true })).toHaveText('Last 30 days');
 await expect(selected.getByText('Last 30 days', { exact: true })).toHaveCount(0);
 await expect(panel.getByRole('region', { name: 'Monthly budget use', exact: true })).toHaveCount(0);
 await expect(daily).toHaveJSProperty('localName', 'acorn-report-card');
 await expect(daily.getByText('Last 30 days', { exact: true })).toHaveCount(0);
 await expect(chart).toBeVisible();
 await expect(budget(page)).toBeHidden();
 await page.setViewportSize({ width: 390, height: 844 });
 await expect(dailySpendSparkline).toBeHidden();
 await expect(selectedTotals.getByText('$84.13', { exact: true })).toBeVisible();
 const totalSpend = selectedTotals.getByRole('group', { name: 'Total spend', exact: true });
 await expect(totalSpend.getByText('Higher than the first recorded day')).toBeVisible();
 await expect(page.getByRole('combobox', { name: 'Cost period', exact: true })).toBeVisible();
 await page.getByRole('tab', { name: 'Budget', exact: true }).click();
 await expect(budget(page).getByRole('heading', { name: 'Funding source' })).toBeVisible();
 await expect(budgetMetrics(page).getByText('$18.13', { exact: true })).toBeVisible();
 await expect(budgetMetrics(page).getByText('$14.88 of $40.00 remaining', { exact: true })).toBeVisible();
 await expect(page.getByRole('combobox', { name: 'Cost period', exact: true })).toHaveCount(0);
 const month = (await budgetMetrics(page).boundingBox())!;
 expect(month.width).toBeGreaterThan(0);
 await expect.poll(() => page.locator('.cost-workspace').evaluate(element => element.scrollWidth > element.clientWidth)).toBe(false);
 await page.getByRole('tab', { name: 'Overview', exact: true }).click();
 const phoneChart = (await chart.boundingBox())!;
 expect(phoneChart.x + phoneChart.width).toBeLessThanOrEqual(390);

 api.records.summary.by_day = [];
 api.records.summary.by_day_model = [];
 await page.reload();
 await expect(daily.getByText('Daily cost detail is incomplete.', { exact: true })).toBeVisible();
});

test('Cost metrics open details from a wide card and a narrow row, and restore focus', async ({ page }) => {
 await installCaps(page);
 await page.setViewportSize({ width: 1280, height: 900 });
 await page.goto('/configuration/cost');
 const spend = page.getByRole('region', { name: 'Spend overview', exact: true });
 const action = spend.getByRole('button', { name: 'View Total spend details', exact: true });
 const details = page.getByRole('dialog', { name: 'Total spend details', exact: true });
 await action.click();
 await expect(details.getByRole('heading', { name: 'Total spend details' })).toBeFocused();
 await expect(details.getByText('Last 30 days', { exact: true })).toBeVisible();
 await expect(details.getByText('$84.13', { exact: true })).toBeVisible();
 await expect(details.getByRole('figure', { name: 'Total spend trend' })).toBeVisible();
 await page.keyboard.press('Escape');
 await expect(details).toBeHidden();
 await expect(action).toBeFocused();

 await page.setViewportSize({ width: 390, height: 844 });
 await action.press('Space');
 await expect(details.getByRole('heading', { name: 'Total spend details' })).toBeFocused();
 await clickSettledClose(details.getByRole('button', { name: 'Close Total spend details' }));
 await expect(details).toBeHidden();
 await expect(action).toBeFocused();
});

for(const scenario of [{base:'P',width:390,height:844,amount:'$84.13'},{base:'XT',width:1280,height:800,amount:'$210.50'}] as const){
test(`changing cost range keeps scroll position and the daily chart while ${scenario.base} results update`,async({page})=>{
 await page.setViewportSize({width:scenario.width,height:scenario.height});
 const api=await installCaps(page,scenario.base);await openBudget(page);await page.getByRole('tab',{name:'Overview',exact:true}).click();await showCostOverview(page);
 const selected=page.getByRole('region',{name:'Spend overview',exact:true});await expect(selected.getByText(scenario.amount,{exact:true}).first()).toBeVisible();
 await showDailySpend(page);if(scenario.base==='P'){await selectTrendMode(page,'Stacked by model');await showTrendTable(page);}
 const control=page.getByRole('combobox',{name:'Cost period',exact:true}),daily=page.getByRole('region',{name:'Daily spend',exact:true});
 await control.scrollIntoViewIfNeeded();
 const geometry=()=>control.evaluate(element=>({top:element.getBoundingClientRect().top,scroll:element.closest('acorn-main-work-area')!.shadowRoot!.querySelector<HTMLElement>('.content')!.scrollTop}));
 const before=await geometry(),pending=costDeferred();api.beforeRead=view=>view==='summary'||view==='reporting'?pending.promise:Promise.resolve();
 api.records.summary.totals.cost_usd=9;api.records.summary.totals.cost_usd_exact='9';
 await range(page,'Last 7 days');await expect.poll(()=>api.calls.filter(call=>call.view==='summary').at(-1)?.url.searchParams.get('range')).toBe('7d');
 const loading=await geometry();expect(Math.abs(loading.top-before.top)).toBeLessThan(2);expect(Math.abs(loading.scroll-before.scroll)).toBeLessThan(2);
 await expect(page.getByRole('status').filter({hasText:'Updating costs…'})).toBeVisible();await expect(daily).toBeVisible();
 await expect(selected).toContainText('Showing Last 30 days while Last 7 days loads');
 if(scenario.base==='P'){await expect(daily.getByRole('tab',{name:'Table',exact:true})).toHaveAttribute('aria-selected','true');await expect(daily.locator('acorn-chart')).toHaveJSProperty('kind','bar');}
 else {const report=page.getByRole('region',{name:'Account portfolio',exact:true});await expect(report).toHaveAttribute('aria-busy','true');await expect(report.getByRole('table',{name:'Account costs',exact:true})).toBeVisible();}
 pending.resolve();await expect(selected.getByText('$9',{exact:true})).toBeVisible();await expect(page.getByText('Updating costs…',{exact:true})).toHaveCount(0);
 const updated=await geometry();expect(Math.abs(updated.top-before.top)).toBeLessThan(2);expect(Math.abs(updated.scroll-before.scroll)).toBeLessThan(2);
 await expect(daily).toBeVisible();if(scenario.base==='P')await expect(trendTable(page).getByRole('columnheader',{name:'Other',exact:true})).toBeVisible();await expect(control).toBeFocused();
});
}

test('Budget keeps calendar-month metrics separate from range spend and remains responsive',async({page})=>{
 await page.setViewportSize({width:1600,height:1100});
 const api=await installCaps(page);await openBudget(page);
 const limits=budget(page),month=budgetMetrics(page);
 await expect(page.getByRole('combobox',{name:'Cost period',exact:true})).toHaveCount(0);
 await expect(month.getByText('$18.13',{exact:true})).toBeVisible();
 const tile = month.locator('acorn-metric-tile');
 await expect(tile).toHaveCount(1);
 await expect(tile.getByText('45.3%',{exact:true})).toBeVisible();
 await expect(tile.getByText('$14.88 of $40.00 remaining',{exact:true})).toBeVisible();
 await expect(tile.getByRole('img',{name:'Recorded this month: $18.13',exact:true})).toBeVisible();
 const donut = tile.locator('acorn-chart');
 await expect(donut).toHaveJSProperty('kind','donut');
 await expect(donut.locator('[data-chart-mark="donut"]').first()).toHaveAttribute('d', /A[^A]+A/);
 const capRegion=limits.getByRole('region',{name:'Monthly cap',exact:true});
 const source=limits.getByRole('region',{name:'Funding source',exact:true});
 for (const [card, title] of [[capRegion, 'Monthly cap'], [source, 'Funding source']] as const) {
  await expect(card).toHaveAttribute('body-surface', 'framed');
  await expect(card.getByRole('heading')).toHaveText([title]);
 }
 const capFrame=capRegion.locator('.body'),sourceFrame=source.locator('.body');
 const expectBudgetCardRow=async()=>{
  const capBox=(await capFrame.boundingBox())!,sourceBox=(await sourceFrame.boundingBox())!;
  expect(capBox.x+capBox.width).toBeLessThan(sourceBox.x);
  expect(capBox.y).toBeCloseTo(sourceBox.y,0);
  expect(capBox.height).toBeCloseTo(sourceBox.height,0);
 };
 await expectBudgetCardRow();
 const facts=source.locator('acorn-information-list').first();
 await expect(facts.locator('dt')).toHaveText(['Explicit cap','Funder']);
 await expect(facts.locator('dd')).toHaveText(['$40.00','Standalone · Tenant · cost-tenant-a']);
 await page.getByRole('tab',{name:'Overview',exact:true}).click();
 const overview=page.getByRole('tabpanel',{name:'Overview',exact:true});
 const selected=overview.getByRole('region',{name:'Spend overview',exact:true});
 const rangeControl=page.getByRole('combobox',{name:'Cost period',exact:true});
 await expect(selected.getByText('$84.13',{exact:true})).toBeVisible();
 await expect(page.getByText(/Applies to Overview, Breakdown/)).toBeHidden();
 const retainedRange=await rangeControl.elementHandle();
 api.records.summary.totals.cost_usd=9;api.records.summary.totals.cost_usd_exact='9';api.records.summary.totals.total_tokens=12;
 await range(page,'Last 7 days');await expect(selected.getByText('$9',{exact:true})).toBeVisible();await expect(selected.getByText('12',{exact:true})).toBeVisible();
 await expect(overview.getByRole('region',{name:'Monthly budget use',exact:true})).toHaveCount(0);
 await page.getByRole('tab',{name:'Breakdown',exact:true}).click();const breakdown=page.getByRole('tabpanel',{name:'Breakdown',exact:true});
 await expect(rangeControl).toBeVisible();
 expect(await rangeControl.evaluate((node,original)=>node===original,retainedRange)).toBe(true);
 await expect(breakdown.getByRole('combobox',{name:'Cost period',exact:true})).toHaveCount(0);
 await expect(breakdown.getByRole('heading',{name:'Spend breakdown',exact:true})).toHaveCount(0);
 await expect(breakdown.getByRole('heading',{name:'By user',exact:true})).toHaveCount(1);
 for (const [heading, tableName] of [['By model', 'Model cost values'], ['By agent', 'Agent cost values']] as const) {
  const card=breakdown.getByRole('region',{name:heading,exact:true});
  await expect(card.getByText('Last 7 days',{exact:true})).toHaveCount(0);
  await expect(card.getByRole('tab',{name:'Chart',exact:true})).toHaveAttribute('aria-selected','true');
  await card.getByRole('tab',{name:'Table',exact:true}).click();
  await expect(card.getByRole('table',{name:tableName,exact:true})).toBeVisible();
 }
 await expect(breakdown.getByRole('table',{name:'User costs',exact:true}).locator('caption')).toHaveCSS('clip-path','inset(50%)');
 await expect(rangeControl).toHaveText('Last 7 days');
 const pending=costDeferred();api.beforeRead=view=>view==='summary'?pending.promise:Promise.resolve();
 await range(page,'Last 90 days');
 const previousRange=breakdown.getByText('Showing Last 7 days while Last 90 days loads.',{exact:true});
 await expect(previousRange).toBeVisible();
 await expect(breakdown.getByRole('table',{name:'Model cost values',exact:true})).toBeVisible();
 pending.resolve();
 await expect(previousRange).toBeHidden();
 await expect(breakdown.getByText('Last 90 days',{exact:true})).toHaveCount(0);
 await page.getByRole('tab',{name:'Overview',exact:true}).click();await showCostOverview(page);await expect(rangeControl).toHaveText('Last 90 days');
 await page.getByRole('tab',{name:'Budget',exact:true}).click();await expect(page.getByRole('combobox',{name:'Cost period',exact:true})).toHaveCount(0);await expect(month.getByText('$18.13',{exact:true})).toBeVisible();
 await openEditor(page);
 await expectBudgetCardRow();
 await page.setViewportSize({width:390,height:844});
 const stackedCap=(await capFrame.boundingBox())!,stackedSource=(await sourceFrame.boundingBox())!;
 expect(stackedSource.x).toBeCloseTo(stackedCap.x,0);
 expect(stackedSource.width).toBeCloseTo(stackedCap.width,0);
 expect(stackedSource.y).toBeGreaterThan(stackedCap.y+stackedCap.height);
 await expect(cap(page)).toBeFocused();
 await expect.poll(()=>page.evaluate(()=>document.documentElement.scrollWidth>innerWidth)).toBe(false);
 await page.getByRole('tab',{name:'Caching',exact:true}).click();
 await expect(rangeControl).toHaveText('Last 90 days');
 await expect(page.getByText(/Applies to Overview, Breakdown/)).toBeHidden();
});

test('cap editing replaces the displayed value and a confirmed save returns to the value without visible success copy',async({page})=>{
 const api=await installCaps(page);await openBudget(page);
 const capRegion=budget(page).getByRole('region',{name:'Monthly cap',exact:true});
 await expect(capRegion.locator('acorn-metric')).toBeVisible();await openEditor(page);
 await expect(capRegion.locator('acorn-metric')).toHaveCount(0);await expect(edit(page)).toHaveCount(0);
 await cap(page).fill('45');await save(page).click();await expect(edit(page)).toBeFocused();
 await expect(capRegion.locator('acorn-metric')).toHaveText('Effective monthly cap$45.00');await expect(cap(page)).toHaveCount(0);
 await expect(capRegion.getByRole('status')).toHaveCSS('clip-path','inset(50%)');
 await expect(capRegion.getByRole('status')).toHaveText('Cap saved.');expect(api.records.budget.monthly_budget_usd).toBe(45);
 await openEditor(page);await cap(page).fill('60');await budget(page).getByRole('button',{name:'Cancel',exact:true}).click();
 await expect(capRegion.locator('acorn-metric')).toHaveText('Effective monthly cap$45.00');expect(api.writes).toHaveLength(1);
});

test('an uncertain cap save keeps verification visible without replaying the write',async({page})=>{
 const api=await installCaps(page),hold=costDeferred();
 await openBudget(page);await openEditor(page);await cap(page).fill('55.25');
 api.control.loseResponse=true;api.beforeWrite=view=>view==='cap'?hold.promise:Promise.resolve();
 await save(page).click();await expect(budget(page).getByText('Saving cap…',{exact:true})).toBeVisible();
 const capRegion=budget(page).getByRole('region',{name:'Monthly cap',exact:true});
 hold.resolve();
 const check=budget(page).getByRole('button',{name:'Check saved budget',exact:true});
 await expect(check).toBeVisible();expect(api.writes).toHaveLength(1);
 await check.click();await expect(budget(page)).toContainText('Cap saved.');await expect(edit(page)).toBeFocused();expect(api.writes).toHaveLength(1);
 await expect(capRegion.getByText('$55.25',{exact:true})).toBeVisible();
});

test('Cost retains a scoped budget draft across page tabs',async({page})=>{
 const api=await installCaps(page,'XI');await openBudget(page);await openEditor(page);
 await cap(page).fill('75.25');const retained=await cap(page).elementHandle();
 const breakdown=page.getByRole('tab',{name:'Breakdown',exact:true});
 await breakdown.click();
 await expect(breakdown).toHaveAttribute('aria-selected','true');
 await expect(page.locator('[data-composition-type="report"]').getByRole('heading',{name:'By model',exact:true})).toBeVisible();
 await expect(page.getByRole('heading',{name:'Cost',exact:true,level:1})).toBeVisible();
 await page.getByRole('tab',{name:'Budget',exact:true}).click();
 await expect(cap(page)).toHaveValue('75.25');
 expect(await cap(page).evaluate((node,original)=>node===original,retained)).toBe(true);
 expect(api.writes).toHaveLength(0);
});
