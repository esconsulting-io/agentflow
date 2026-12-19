import {admissionBalanceWire as admissionBalance} from '../fixtures/sdk3-cost';
import {expect,test,type Page} from '@playwright/test';
import {installCost,openCost,range,selectTrendMode,trendCard} from './cost-fixture';
import type { ChartValue } from '@esconsulting-io/acorn-ui-vue';
import {installUsers,openUser,userEditor,userField} from './cost-user-fixture';
import {costDeferred} from '../fixtures/cost-api';
const users=(page:Page)=>page.getByRole('table',{name:'User costs',exact:true});
const budgets=(page:Page)=>page.getByRole('table',{name:'User budgets',exact:true});
const models=(page:Page)=>page.getByRole('table',{name:'Model cost share',exact:true});
const agents=(page:Page)=>page.getByRole('table',{name:'Agent costs',exact:true});
const details=(page:Page)=>page.getByRole('dialog',{name:'cost-user-1 usage details',exact:true});
async function breakdown(page:Page){await openCost(page);await page.getByRole('tab',{name:'Breakdown',exact:true}).click();await expect(page.getByRole('tabpanel',{name:'Breakdown',exact:true})).toBeVisible();}
async function budgetTab(page:Page){await page.getByRole('tab',{name:'Budget',exact:true}).click();await expect(page.getByRole('tabpanel',{name:'Budget',exact:true})).toBeVisible();}
const inspect=(page:Page,id='cost-user-1')=>page.getByRole('button',{name:`View usage for ${id}`,exact:true});

test('local/cost.breakdown.model',async({page})=>{
 const api=await installCost(page);await breakdown(page);await expect(models(page).getByRole('rowheader')).toHaveText(['synthetic-model-1','synthetic-model-3','synthetic-model-5','synthetic-model-2','synthetic-model-4','Other']);await expect(models(page).getByRole('row',{name:'Other 4.125',exact:true})).toHaveCount(1);
 api.records.host.presentation='scoped';api.records.host.pooledBudgets=true;await breakdown(page);await expect(models(page).getByRole('rowheader')).toHaveText(['synthetic-model-1','synthetic-model-3','synthetic-model-2','synthetic-model-4','Other']);await expect(models(page).getByRole('row',{name:'Other 9.125',exact:true})).toHaveCount(1);await expect(users(page)).toHaveCount(0);
});
test('local/cost.breakdown.model-colors · related models share a color family and a labeled group across charts', async ({ page }) => {
 const api = await installCost(page);
 const providers = ['openrouter', 'openai', 'openrouter', 'anthropic', 'open-router', 'google'];
 for (const row of [...api.records.summary.by_model, ...api.records.summary.by_day_model]) {
  row.provider = providers[Number(row.model.split('-').at(-1)) - 1]!;
 }
 const chart = page.getByRole('region', { name: 'By model', exact: true }).locator('acorn-chart');
 const colors = () => chart.evaluate(element => {
  const legend = Array.from(element.shadowRoot!.querySelectorAll('i.swatch'), swatch => getComputedStyle(swatch).backgroundColor);
  const slices = Array.from(element.shadowRoot!.querySelectorAll('svg [data-chart-row]'))
   .sort((a, b) => Number(a.getAttribute('data-chart-row')) - Number(b.getAttribute('data-chart-row')))
   .map(slice => getComputedStyle(slice).fill);
  return { legend, slices };
 });

 await breakdown(page);
 await expect.poll(async () => new Set((await colors()).legend).size).toBe(6);
 const packageColors = await colors();
 expect(packageColors.slices).toEqual(packageColors.legend);
 const legend = chart.getByRole('group', { name: 'Chart legend', exact: true });
 await expect(legend.getByRole('group', { name: 'OpenRouter' }).locator('.legend-label')).toHaveText([
  'synthetic-model-1', 'synthetic-model-3', 'synthetic-model-5',
 ]);
 await expect(legend.getByRole('group', { name: 'OpenAI' }).locator('.legend-label')).toHaveText(['synthetic-model-2']);
 await expect(legend.getByRole('group', { name: 'Anthropic' }).locator('.legend-label')).toHaveText(['synthetic-model-4']);
 const value = (element: Element) => (element as Element & { value: ChartValue }).value;
 const donut = await chart.evaluate(value);
 expect(donut.data.map(slice => slice.label)).toEqual([
  'synthetic-model-1', 'synthetic-model-3', 'synthetic-model-5', 'synthetic-model-2', 'synthetic-model-4', 'Other',
 ]);
 expect(donut.data.map(slice => slice.color)).toEqual([
  expect.stringContaining('--acorn-chart-category-violet'),
  expect.stringContaining('--acorn-chart-category-violet'),
  expect.stringContaining('--acorn-chart-category-violet'),
  'var(--acorn-chart-category-aqua)',
  'var(--acorn-chart-category-coral)',
  'var(--acorn-chart-axis-color)',
 ]);
 const markers = chart.locator('.legend .swatch');
 for (const marker of await markers.all()) {
  await expect(marker).toHaveCSS('inline-size', '8px');
  await expect(marker).toHaveCSS('block-size', '8px');
 }

 await page.getByRole('tab', { name: 'Overview' }).click();
 await selectTrendMode(page, 'Stacked by model');
 const trend = trendCard(page).locator('acorn-chart');
 await expect(trend.locator('.legend .swatch')).toHaveCount(6);
 await expect(trend.getByRole('group', { name: 'OpenRouter' }).locator('.legend-label')).toHaveText([
  'synthetic-model-1', 'synthetic-model-3', 'synthetic-model-5',
 ]);
 expect((await trend.evaluate(value)).series.map(series => [series.id, series.color]))
  .toEqual(donut.data.map(slice => [slice.id, slice.color]));
 expect(await trend.locator('.legend .swatch').evaluateAll(swatches =>
  swatches.map(swatch => getComputedStyle(swatch).backgroundColor))).toEqual(packageColors.legend);

 api.records.host.presentation = 'scoped';
 api.records.host.pooledBudgets = true;
 await page.setViewportSize({ width: 390, height: 844 });
 await breakdown(page);
 await expect.poll(async () => new Set((await colors()).legend).size).toBe(5);
 const scopedColors = await colors();
 expect(scopedColors.slices).toEqual(scopedColors.legend);
 expect(scopedColors.legend.at(-1)).toBe(packageColors.legend.at(-1));
 await expect(legend.getByRole('group', { name: 'OpenRouter' }).locator('.legend-label')).toHaveText([
  'synthetic-model-1', 'synthetic-model-3',
 ]);
 for (const marker of await markers.all()) {
  await expect(marker).toHaveCSS('inline-size', '8px');
  await expect(marker).toHaveCSS('block-size', '8px');
 }
});
test('local/cost.breakdown.agent',async({page})=>{
 const api=await installCost(page);api.records.summary.by_agent.reverse();api.records.summary.by_agent.push({agent_id:'cost-zero',agent_name:'Zero cost guide',cost_usd:0,cost_usd_exact:'0',requests:1});await breakdown(page);await expect(agents(page).getByRole('rowheader')).toHaveText(['Synthetic assistant','Synthetic guide','Zero cost guide']);
 api.records.host.presentation='scoped';await breakdown(page);await expect(agents(page).getByRole('rowheader')).toHaveText(['Synthetic guide','Synthetic assistant']);expect(api.calls.every(c=>c.method==='GET')).toBe(true);
});
test('local/cost.breakdown.user',async({page})=>{
 const api=await installCost(page);
 api.records.enforcement.principals.push({...admissionBalance(api.records.enforcement.primary_budget),limit_enabled:true,can_update:false,principal_id:'diagnostics-only',principal_kind:'service',settled_usd:6,settled_usd_exact:'6',reserved_usd:0,reserved_usd_exact:'0',authorized_usd:6,authorized_usd_exact:'6',cap_usd:10,cap_usd_exact:'10',remaining_usd:4,remaining_usd_exact:'4'});
 api.records.summary.by_user.push({...api.records.summary.by_user[0],user_id:null,principal_type:'service',cost_usd:0,cost_usd_exact:'0',requests:0});
 await breakdown(page);
 await expect(users(page).getByRole('columnheader')).toHaveText(['User','Spend','Requests'],{useInnerText:true});
 await expect(budgets(page)).toBeHidden();
 await budgetTab(page);
 await expect(budgets(page).getByRole('columnheader')).toHaveText(['User','Cap','Remaining','Actions'],{useInnerText:true});
 const diagnosticBudget=budgets(page).getByRole('row',{name:/diagnostics-only/});
 await expect(diagnosticBudget.getByRole('cell',{name:'$10.00',exact:true})).toBeVisible();
 await expect(diagnosticBudget.getByRole('cell',{name:'$4.00',exact:true})).toBeVisible();
 const budget=budgets(page).getByRole('row',{name:/cost-user-1/});
 await expect(budget.getByRole('cell',{name:'$20.00',exact:true})).toBeVisible();
 await expect(budget.getByRole('cell',{name:'$5.00',exact:true})).toBeVisible();
 await page.getByRole('tab',{name:'Breakdown',exact:true}).click();
 await expect(users(page).getByText('Unattributed',{exact:true})).toBeVisible();
 const usage = users(page).getByRole('row',{name:/cost-user-1/});
 await expect(usage).toContainText('$50.00');
 await expect(usage.getByRole('cell').last()).toHaveText('20');
 await expect(users(page).getByRole('row',{name:/diagnostics-only/})).toHaveCount(0);

 api.records.summary.by_user[0] = {...api.records.summary.by_user[0],cost_usd:15,requests:6};
 await range(page,'Last 7 days');
 await expect(usage).toContainText('$15.00');
 await expect(usage.getByRole('cell').last()).toHaveText('6');
 expect(api.calls.some(call=>call.view==='summary'&&call.url.searchParams.get('range')==='7d')).toBe(true);
 await page.getByRole('tab',{name:'Overview',exact:true}).click();
 await expect(page.getByRole('combobox',{name:'Cost period'})).toHaveText('Last 7 days');
 await page.getByRole('tab',{name:'Breakdown',exact:true}).click();
 await expect(usage).toContainText('$15.00');
 await expect(inspect(page,'Unattributed')).toHaveCount(0);

 api.records.host.presentation='scoped';
 await breakdown(page);
 await expect(users(page).getByRole('columnheader')).toHaveText(['User','Spend','Requests'],{useInnerText:true});
 await budgetTab(page);
 await expect(budgets(page).getByRole('columnheader')).toHaveText(['User','Cap','Remaining','Cap used','Actions'],{useInnerText:true});
 await expect(inspect(page)).toHaveCount(0);
});
test('local/cost.breakdown.table.sort',async({page})=>{
 await installCost(page);await breakdown(page);
 async function sortColumn(table:ReturnType<typeof users>,column:string,direction:'ascending'|'descending'|'clear'){
  const button=table.getByRole('button',{name:`${column} sorting`,exact:true}),header=table.getByRole('columnheader').filter({has:page.getByRole('button',{name:`${column} sorting`,exact:true})});await button.click();await page.getByRole('menuitem',{name:direction==='clear'?'Clear sorting':`Sort ${direction}`,exact:true}).click();
  if(direction==='clear')await expect(header).not.toHaveAttribute('aria-sort');else await expect(header).toHaveAttribute('aria-sort',direction);
 }
 for(const column of ['User','Spend','Requests']){await sortColumn(users(page),column,'ascending');if(column==='Spend')await expect(users(page).locator('tbody tr').first()).toContainText('cost-user-2');await sortColumn(users(page),column,'descending');await sortColumn(users(page),column,'clear');}
 await budgetTab(page);for(const column of ['User','Cap','Remaining']){await sortColumn(budgets(page),column,'ascending');await sortColumn(budgets(page),column,'descending');await sortColumn(budgets(page),column,'clear');}
 await page.getByRole('tab',{name:'Breakdown',exact:true}).click();
 await inspect(page).click();const table=details(page).getByRole('table',{name:'User model costs',exact:true});for(const column of ['Model','Provider','Cost']){await sortColumn(table,column,'ascending');await sortColumn(table,column,'descending');await sortColumn(table,column,'clear');}
});
test('local/cost.breakdown.table.page',async({page})=>{
 const api=await installCost(page,'N'),row=api.records.summary.by_user[0];api.records.summary.by_user=Array.from({length:25},(_,i)=>({...row,user_id:`cost-user-${String(i+1).padStart(2,'0')}`,cost_usd:i+1,cost_usd_exact:String(i+1),requests:1}));api.records.summary.totals.cost_usd=325;api.records.summary.totals.cost_usd_exact='325';await breakdown(page);const pages=page.getByRole('group',{name:'User cost pages'});await expect(users(page).locator('tbody tr')).toHaveCount(20);await expect(pages.getByRole('button',{name:'Previous page',exact:true})).toBeDisabled();await pages.getByRole('button',{name:'Last page',exact:true}).click();await expect(users(page).locator('tbody tr')).toHaveCount(5);await expect(pages.getByRole('button',{name:'Next page',exact:true})).toBeDisabled();await pages.getByRole('button',{name:'First page',exact:true}).click();await expect(users(page).locator('tbody tr')).toHaveCount(20);await pages.getByRole('button',{name:'Next page',exact:true}).click();await pages.getByRole('button',{name:'Previous page',exact:true}).click();await expect(users(page).locator('tbody tr')).toHaveCount(20);
});
test('local/cost.user-detail.open',async({page})=>{
 const api=await installCost(page);await breakdown(page);await range(page,'Last 7 days');await inspect(page).click();await expect(details(page)).toBeVisible();await expect(details(page).getByRole('table',{name:'User model costs',exact:true})).toBeVisible();await expect(details(page).getByText('6 requests · $17.25 in the selected range',{exact:true})).toBeVisible();const call=api.calls.find(c=>c.view==='userDetail')!;expect(call.url.searchParams.get('userId')).toBe('cost-user-1');expect(call.url.searchParams.get('range')).toBe('7d');await expect(details(page).getByRole('columnheader')).toHaveText(['Model','Provider','Cost'],{useInnerText:true});await details(page).getByRole('button',{name:'Close',exact:true}).click();api.records.host.capabilities=api.records.host.capabilities.filter(c=>c!=='userDetail');await breakdown(page);await expect(inspect(page)).toHaveCount(0);
});
test('local/cost.user-detail.loading',async({page})=>{
 const api=await installCost(page),hold=costDeferred();api.beforeRead=view=>view==='userDetail'?hold.promise:Promise.resolve();await breakdown(page);await inspect(page).click();await expect(details(page).getByText('Loading user details…',{exact:true})).toBeVisible();await details(page).getByRole('button',{name:'Close',exact:true}).click();hold.resolve();await expect(details(page)).toHaveCount(0);await expect(inspect(page)).toBeFocused();
});
test('local/cost.user-detail.empty',async({page})=>{
 const api=await installCost(page);api.records.summary.by_model=[];await breakdown(page);await inspect(page).click();await expect(details(page).getByRole('paragraph').filter({hasText:/^This user has no model usage in the selected range\.$/})).toBeVisible();await expect(details(page).getByRole('alert')).toHaveCount(0);
});
test('local/cost.user-detail.error',async({page})=>{
 const api=await installCost(page);api.failures.set('userDetail',503);await breakdown(page);await inspect(page).click();await expect(details(page).getByRole('alert')).toContainText('User usage details unavailable.');await expect(details(page).getByRole('button',{name:'Retry user details',exact:true})).toBeVisible();await expect(details(page).getByText('This user has no model usage in the selected range.',{exact:true})).toHaveCount(0);
});
test('local/cost.user-detail.retry',async({page})=>{
 const api=await installCost(page);api.failures.set('userDetail',503);await breakdown(page);await inspect(page).click();const retry=details(page).getByRole('button',{name:'Retry user details',exact:true});await expect(retry).toBeVisible();await retry.click();await expect(retry).toBeEnabled();api.failures.delete('userDetail');await retry.click();await expect(details(page).getByRole('table',{name:'User model costs',exact:true}).locator('tbody tr')).toHaveCount(2);expect(api.calls.filter(c=>c.view==='userDetail').every(c=>c.url.searchParams.get('userId')==='cost-user-1')).toBe(true);
});
test('local/cost.user-detail.close',async({page})=>{
 await installCost(page);await breakdown(page);for(const method of ['footer','header','escape','outside']){await inspect(page).click();await expect(details(page)).toBeVisible();if(method==='footer')await details(page).getByRole('button',{name:'Close',exact:true}).click();if(method==='header')await details(page).getByRole('button',{name:'Close user usage details',exact:true}).click();if(method==='escape')await page.keyboard.press('Escape');if(method==='outside')await page.mouse.click(1,1);await expect(details(page)).toHaveCount(0);await expect(inspect(page)).toBeFocused();await expect(page.getByRole('tab',{name:'Breakdown',exact:true})).toHaveAttribute('aria-selected','true');}
});
test('local/cost.breakdown.distinguish-unavailable',async({page})=>{
 const api=await installCost(page);api.failures.set('enforcement',503);
 const usageRequest=(url:URL)=>url.pathname==='/demo/cost/summary'&&url.searchParams.get('range')!=='all';
 await page.route(usageRequest,route=>route.fulfill({status:503,json:{message:'Synthetic usage failure'}}));
 await breakdown(page);
 await expect(page.getByRole('alert')).toContainText('Cost breakdown unavailable.');
 await expect(page.getByText('No user usage yet',{exact:true})).toHaveCount(0);
 await expect(page.getByText('No model usage yet',{exact:true})).toHaveCount(0);
 await expect(budgets(page)).toBeHidden();
 await page.unroute(usageRequest);
 await page.getByRole('button',{name:'Retry cost breakdown',exact:true}).click();
 await expect(users(page)).toBeVisible();
 await budgetTab(page);
 await expect(budgets(page).getByRole('row',{name:/cost-user-1/})).toBeVisible();
 api.records.enforcement.principals.push({...admissionBalance(api.records.enforcement.primary_budget) as (typeof api.records.enforcement.principals)[number],limit_enabled:true,can_update:false,principal_id:'after-recovery',principal_kind:'service'});
 await budgetTab(page);
 await expect(page.getByRole('alert')).toContainText('Couldn’t load budget enforcement details.');
 await expect(users(page)).toBeHidden();
 await expect(budgets(page).getByRole('row',{name:/after-recovery/})).toHaveCount(0);
 api.failures.delete('enforcement');
 await page.getByRole('button',{name:'Retry budget enforcement details',exact:true}).click();
 await expect(budgets(page).getByRole('row',{name:/after-recovery/})).toHaveCount(1);
});
test('local/cost.breakdown.budget-roster-independent',async({page})=>{
 const api=await installUsers(page,'N'),read=api.read.bind(api);
 api.read=(view,url)=>{
  const data=read(view,url);
  if(view==='summary'&&url.searchParams.get('range')==='7d'){
   const summary=data as typeof api.records.summary;
   summary.by_user=summary.by_user.filter(user=>user.user_id!=='cost-user-1');
  }
  return data;
 };
 const budgetRequest=(url:URL)=>url.pathname==='/demo/cost/summary'&&url.searchParams.get('range')==='all';
 await page.route(budgetRequest,route=>route.fulfill({status:503,json:{message:'Synthetic budget failure'}}));
 await openCost(page);
 await budgetTab(page);
 const retry=page.getByRole('button',{name:'Retry monthly user budgets',exact:true});
 await expect(retry).toBeVisible();
 await expect(users(page)).toBeHidden();
 await page.unroute(budgetRequest);
 await retry.focus();
 await retry.press('Enter');
 const budgetRow=budgets(page).getByRole('row',{name:/cost-user-1/});
 await expect(budgetRow.getByRole('cell',{name:'$20.00',exact:true})).toBeVisible();
 await expect(budgetRow.getByRole('cell',{name:'$5.00',exact:true})).toBeVisible();
 const budgetReads=api.calls.filter(call=>budgetRequest(call.url)).length;
 await page.getByRole('tab',{name:'Breakdown',exact:true}).click();
 await expect(users(page).getByRole('row',{name:/cost-user-1/})).toBeVisible();
 await range(page,'Last 7 days');
 await expect(users(page).getByRole('row',{name:/cost-user-1/})).toHaveCount(0);
 expect(api.calls.filter(call=>budgetRequest(call.url))).toHaveLength(budgetReads);
 await budgetTab(page);
 const editableBudgetRow=budgets(page).getByRole('row',{name:/cost-user-1/});
 await openUser(page,'N');
 await userField(page).fill('25');
 await userEditor(page,'N').getByRole('button',{name:'Save user cap',exact:true}).click();
 await expect(userEditor(page,'N')).toHaveCount(0);
 await expect(editableBudgetRow.getByRole('cell',{name:'$25.00',exact:true})).toBeVisible();
});
test('local/cost.breakdown.labels',async({page})=>{
 const api = await installCost(page);
 Object.assign(api.records.summary.by_model[0], { provider: 'openai', model: 'openai/gpt-5.4-mini' });
 Object.assign(api.records.summary.by_model[1], { provider: 'openrouter', model: 'openrouter/openai/gpt-5.4-mini' });
 Object.assign(api.records.summary.by_model[2], { provider: 'openai', model: 'openai/gpt-5.4-nano' });
 await breakdown(page);
 await expect(models(page).getByRole('rowheader')).toHaveText([
  'OpenAI - GPT-5.4 Mini', 'GPT-5.4 Nano', 'OpenRouter - GPT-5.4 Mini', 'synthetic-model-4', 'synthetic-model-5', 'Other',
 ]);
 const card = page.getByRole('region', { name: 'By model', exact: true });
 await card.getByRole('tab', { name: 'Table', exact: true }).click();
 await expect(card.getByRole('table', { name: 'Model cost values', exact: true }).getByRole('rowheader')).toHaveText([
  'OpenAI - GPT-5.4 Mini', 'OpenRouter - GPT-5.4 Mini', 'GPT-5.4 Nano', 'synthetic-model-4', 'synthetic-model-5', 'Other',
 ]);
 expect(api.calls.every(call => call.method === 'GET')).toBe(true);
});
