import {showCostSection} from './cost-fixture';
import {test,expect,type Page} from '@playwright/test';
import {connectCost} from './cost-sdk-fixture';
import {budget,cap,edit,save,openEditor} from './cost-cap-fixture';
async function chooseTenant(page:Page,name:string){await page.getByRole('combobox',{name:'Tenant',exact:true}).click();await page.getByRole('option',{name,exact:true}).click();await page.getByRole('button',{name:'Open tenant',exact:true}).click();}
async function chooseRoot(page:Page){const provider=page.getByRole('combobox',{name:'Hierarchy provider',exact:true}),open=page.getByRole('button',{name:/^Open (agents|workspace)$/});await expect.poll(async()=>await provider.count()>0||await open.isEnabled().catch(()=>false)).toBe(true);if(await provider.count()){await provider.click();await page.getByRole('option',{name:'Standalone',exact:true}).click();}await page.getByRole('button',{name:/^Open (agents|workspace)$/}).click();await showCostSection(page,'Monthly cap');await expect(budget(page)).toBeVisible();}
async function changeTenant(page:Page,name:string){const expand=page.getByRole('button',{name:'Expand navigation',exact:true});if(await expand.isVisible())await expand.click();await page.getByRole('button',{name:'Change workspace',exact:true}).click();await chooseTenant(page,name);await chooseRoot(page);}

test('sdk/cost.standalone.entry — native tenant selection precedes Cost data and keeps exact saved state isolated',async({context,page})=>{
 const demo:string[]=[];page.on('request',request=>{if(new URL(request.url()).pathname.startsWith('/demo/cost/'))demo.push(request.url());});
 const {wire}=await connectCost(context,page,{standalone:true});await expect(page.getByRole('combobox',{name:'Tenant',exact:true})).toBeVisible();expect(wire.calls.filter(call=>call.path.includes('/budget')||call.path.includes('/usage/'))).toHaveLength(0);
 await chooseTenant(page,'cost-tenant-a');await showCostSection(page,'Monthly cap');await expect(edit(page)).toBeEnabled();await openEditor(page);await cap(page).fill('17.015');await save(page).click();await expect(budget(page)).toContainText('Cap saved.');expect(wire.api.records.budget.monthly_budget_usd).toBe(17.015);expect(wire.otherApi.records.budget.monthly_budget_usd).toBe(777.015);
 expect(wire.calls.filter(call=>call.path.includes('/budget')||call.path.includes('/usage/')).every(call=>call.headers.get('x-agentflow-tenant')==='cost-tenant-a')).toBe(true);expect(wire.calls.filter(call=>call.path.endsWith('/access/tenants')).every(call=>!call.headers.has('x-agentflow-tenant'))).toBe(true);expect(demo).toEqual([]);expect(new URL(page.url()).searchParams.get('tenant')).toBe('cost-tenant-a');
});
test('sdk/cost.standalone.unknown — A/B/A tenant client replacement retains the original unconfirmed operation without replay',async({context,page})=>{
 const {wire}=await connectCost(context,page,{standalone:true,query:'tenant=cost-tenant-a&provider=standalone&scopeType=tenant'});await showCostSection(page,'Monthly cap');await expect(edit(page)).toBeEnabled();wire.api.control.loseResponse=true;await openEditor(page);await cap(page).fill('17.015');await save(page).click();await expect(budget(page).getByRole('button',{name:'Check saved budget',exact:true})).toBeVisible();expect(wire.api.writes).toHaveLength(1);
 await changeTenant(page,'cost-tenant-b');await showCostSection(page,'Monthly cap');await expect(edit(page)).toBeEnabled();await openEditor(page);await expect(cap(page)).toHaveValue('777.015');await budget(page).getByRole('button',{name:'Cancel',exact:true}).click();expect(wire.otherApi.writes).toHaveLength(0);
 await changeTenant(page,'cost-tenant-a');await showCostSection(page,'Monthly cap');await expect(edit(page)).toBeDisabled();const check=budget(page).getByRole('button',{name:'Check saved budget',exact:true});await expect(check).toBeVisible();await check.click();await expect(budget(page)).toContainText('Cap saved.');await showCostSection(page,'Monthly cap');await expect(edit(page)).toBeEnabled();expect(wire.api.writes).toHaveLength(1);expect(wire.otherApi.writes).toHaveLength(0);expect(wire.calls.filter(call=>call.method==='PUT')).toHaveLength(1);
});
test('sdk/cost.standalone.denied — an unlisted URL tenant cannot hydrate a fallback Cost owner',async({context,page})=>{
 const {wire}=await connectCost(context,page,{standalone:true,query:'tenant=unlisted-client-choice&provider=standalone&scopeType=tenant'});await expect(page.getByRole('alert')).toContainText('authorized tenant');await expect(budget(page)).toHaveCount(0);expect(wire.calls.filter(call=>call.path.includes('/budget')||call.path.includes('/usage/'))).toHaveLength(0);
});

test('main tenant switching rejects an unlisted deep link before loading Cost data',async({context,page})=>{
 const {wire}=await connectCost(context,page,{tenantSwitching:true,query:'tenant=unlisted-client-choice&provider=standalone&scopeType=tenant'});
 await expect(page.getByRole('alert')).toContainText('authorized tenant');
 await expect(budget(page)).toHaveCount(0);
 await page.getByRole('button',{name:'Choose a tenant again',exact:true}).click();
 await expect(page.getByRole('combobox',{name:'Tenant',exact:true})).toBeVisible();
 expect(new URL(page.url()).searchParams.has('tenant')).toBe(false);
 expect(wire.calls.filter(call=>call.path.includes('/budget')||call.path.includes('/usage/'))).toHaveLength(0);
});
test('sdk/cost.standalone.permission — server role loss stops an open cap update before financial submission',async({context,page})=>{
 const {wire}=await connectCost(context,page,{standalone:true,query:'tenant=cost-tenant-a&provider=standalone&scopeType=tenant'});await showCostSection(page,'Monthly cap');await expect(edit(page)).toBeEnabled();await openEditor(page);await cap(page).fill('31');wire.tenantRoles.set('cost-tenant-a','member');await save(page).click();await expect(page.getByRole('button',{name:'Retry Cost workspace',exact:true})).toBeVisible();await expect(budget(page)).toHaveCount(0);expect(wire.api.writes).toHaveLength(0);expect(wire.calls.filter(call=>call.method==='PUT')).toHaveLength(0);
});

test('main tenant switching retains an unresolved Cost write across A/B/A without replay',async({context,page})=>{
 const {wire}=await connectCost(context,page,{tenantSwitching:true});
 async function openTenant(name:string){
  await page.getByRole('combobox',{name:'Tenant',exact:true}).click();
  await page.getByRole('option',{name:new RegExp('^'+name+' · Admin$')}).click();
  await page.getByRole('button',{name:'Open tenant',exact:true}).click();
  const scope=page.getByRole('button',{name:'Open agents',exact:true});
  await expect(page.getByRole('heading',{name:'Cost',exact:true,level:1}).or(scope)).toBeVisible();
  if(await scope.isVisible())await scope.click();
  await page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'Cost',exact:true}).click();
  await showCostSection(page,'Monthly cap');await expect(budget(page)).toBeVisible();
 }
 async function switchTenant(name:string){
  const expand=page.getByRole('button',{name:'Expand navigation',exact:true});if(await expand.isVisible())await expand.click();
  await page.getByRole('button',{name:'Change tenant',exact:true}).click();await openTenant(name);
 }
 await openTenant('cost-tenant-a');wire.api.control.loseResponse=true;
 await openEditor(page);await cap(page).fill('17.015');await save(page).click();
 await expect(budget(page).getByRole('button',{name:'Check saved budget',exact:true})).toBeVisible();
 await switchTenant('cost-tenant-b');await showCostSection(page,'Monthly cap');await expect(edit(page)).toBeEnabled();expect(wire.otherApi.writes).toHaveLength(0);
 await switchTenant('cost-tenant-a');await showCostSection(page,'Monthly cap');await expect(edit(page)).toBeDisabled();
 await budget(page).getByRole('button',{name:'Check saved budget',exact:true}).click();
 await expect(budget(page)).toContainText('Cap saved.');await showCostSection(page,'Monthly cap');await expect(edit(page)).toBeEnabled();
 expect(wire.api.writes).toHaveLength(1);expect(wire.otherApi.writes).toHaveLength(0);
 expect(wire.calls.filter(call=>call.method==='PUT')).toHaveLength(1);
});
