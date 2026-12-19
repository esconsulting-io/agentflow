import {showCostSection} from './cost-fixture';
import {test,expect} from '@playwright/test';
import {connectCost} from './cost-sdk-fixture';
import {budget,cap,edit,save,openEditor} from './cost-cap-fixture';
import {userEdit,userMenuButton,userEditor,userField,openUser} from './cost-user-fixture';
import {range} from './cost-fixture';
test('sdk/cost.picker — a fresh workspace selected through the native picker mounts the Cost SDK repository',async({context,page})=>{
 const errors:string[]=[];page.on('pageerror',error=>errors.push(error.message));await connectCost(context,page,{query:''});await expect(page.getByRole('combobox',{name:'Hierarchy provider',exact:true})).toHaveCount(0);await page.getByRole('button',{name:/^Open (agents|workspace)$/}).click();await showCostSection(page,'Monthly cap');await expect(edit(page)).toBeEnabled();expect(errors).toEqual([]);
});
test('sdk/cost.entry.ready — live Cost deep link survives callback',async({context,page})=>{
 const {auth}=await connectCost(context,page);
 expect(auth.tokenRequests()).toBe(1);
 await expect(page.getByRole('heading',{name:'Cost',exact:true, level: 1})).toBeVisible();
 await showCostSection(page,'Monthly cap');await expect(page.getByRole('region',{name:'Budget settings',exact:true})).toBeVisible();
});
test('sdk/cost.persistence — exact and inherited tenant and user caps come from separate saved reads',async({context,page})=>{
 const {wire}=await connectCost(context,page);await showCostSection(page,'Monthly cap');await expect(edit(page)).toBeEnabled();await openEditor(page);await cap(page).fill('17.015');await save(page).click();await expect(budget(page)).toContainText('Cap saved.');await expect(edit(page)).toBeFocused();
 expect(wire.api.records.budget.monthly_budget_usd).toBe(17.015);expect(wire.api.writes).toHaveLength(1);
 await page.getByRole('link',{name:'Usage',exact:true}).click();await page.getByRole('link',{name:'Cost',exact:true}).click();await openEditor(page);await expect(cap(page)).toHaveValue('17.015');await cap(page).fill('');await save(page).click();await expect(budget(page)).toContainText('Inherited / default');expect(wire.api.records.budget.monthly_budget_usd).toBeNull();
  await page.getByRole('tab',{name:'Budget',exact:true}).click();await openUser(page);await userField(page).fill('12.015');await userEditor(page).getByRole('button',{name:'Save user cap',exact:true}).click();await expect(userEditor(page)).toHaveCount(0);await expect(userMenuButton(page)).toBeFocused();expect(wire.api.users.get('cost-user-1')!.monthly_budget_usd).toBe(12.015);
 await openUser(page);await expect(userField(page)).toHaveValue('12.015');await userField(page).fill('');await userEditor(page).getByRole('button',{name:'Save user cap',exact:true}).click();await expect(userEditor(page)).toHaveCount(0);expect(wire.api.users.get('cost-user-1')!.monthly_budget_usd).toBeNull();expect(wire.api.userWrites).toHaveLength(2);
 expect(wire.calls.filter(call=>call.path.endsWith('/users/query')).length).toBeGreaterThan(2);expect(wire.calls.some(call=>call.path.includes('/prepare'))).toBe(false);
});
test('sdk/cost.unknown — one possibly committed native write needs a read-only check before any retry',async({context,page})=>{
 const {wire}=await connectCost(context,page);await showCostSection(page,'Monthly cap');await expect(edit(page)).toBeEnabled();wire.api.control.loseResponse=true;await openEditor(page);await cap(page).fill('17.015');await save(page).click();
 const check=budget(page).getByRole('button',{name:'Check saved budget',exact:true});await expect(check).toBeVisible();await expect(save(page)).toBeDisabled();expect(wire.api.writes).toHaveLength(1);expect(wire.calls.filter(call=>call.method==='PUT')).toHaveLength(1);
 await check.click();await expect(budget(page)).toContainText('Cap saved.');await expect(edit(page)).toBeFocused();expect(wire.calls.filter(call=>call.method==='PUT')).toHaveLength(1);
});
test('sdk/cost.scoped.conflict — full ancestry and locked saved policy control a scoped cap',async({context,page})=>{
 const {wire}=await connectCost(context,page,{base:'XI'});await showCostSection(page,'Monthly cap');await expect(edit(page)).toBeEnabled();await openEditor(page);await cap(page).fill('17.015');wire.api.records.policy.lockVersion++;
 await save(page).click();const reload=budget(page).getByRole('button',{name:'Reload saved policy',exact:true});await expect(reload).toBeVisible();await expect(save(page)).toBeDisabled();expect(wire.api.writes).toHaveLength(0);
 await reload.click();await expect(cap(page)).toHaveValue('17.015');await expect(save(page)).toBeEnabled();await save(page).click();await expect(budget(page)).toContainText('Cap saved.');expect(wire.api.writes).toHaveLength(1);
 const writes=wire.calls.filter(call=>call.path.endsWith('/overrides/budget'));expect(writes).toHaveLength(2);expect(writes[1]!.body.path).toEqual(wire.context.path!.path);expect(JSON.parse(writes[1]!.headers.get('x-agentflow-scope-path')!)).toHaveLength(3);
 expect(wire.calls.some(call=>call.path.endsWith('/enforcement-reconciliation')||call.path.endsWith('/user-breakdown'))).toBe(false);
});
test('sdk/cost.permission — fresh permission rejection removes an open editor without sending its write',async({context,page})=>{
 const {wire}=await connectCost(context,page);await showCostSection(page,'Monthly cap');await expect(edit(page)).toBeEnabled();await openEditor(page);await cap(page).fill('81');wire.identities.get('local-fixture-access-token')!.admin=false;await save(page).click();
 await expect(page.getByText('Only administrators can view costs here.',{exact:true}).filter({visible:true}).first()).toBeVisible();await expect(page.getByRole('heading',{name:'Cost',exact:true, level: 1})).toBeFocused();await expect(cap(page)).toHaveCount(0);expect(wire.calls.filter(call=>call.method==='PUT')).toHaveLength(0);expect(wire.api.writes).toHaveLength(0);
});
test('sdk/cost.session — late authentication failure retires data while retaining focus outside Cost',async({context,page})=>{
 const {wire}=await connectCost(context,page);await showCostSection(page,'Monthly cap');await expect(edit(page)).toBeEnabled();const priorSummaryCount=wire.calls.filter(call=>call.path.endsWith('/summary')).length;let release!:()=>void;const gate=new Promise<void>(done=>{release=done;});wire.failures.set('GET /api/v1/admin/usage/summary',401);wire.setBefore(async path=>{if(path.endsWith('/summary'))await gate;});
 await page.getByRole('tab',{name:'Overview',exact:true}).click();await range(page,'Last 7 days');const outside=page.getByRole('link',{name:'Usage',exact:true});await outside.focus();release();await expect(page.getByRole('button',{name:'Retry Cost workspace',exact:true})).toBeVisible();await expect(outside).toBeFocused();await expect(budget(page)).toHaveCount(0);
 expect(wire.calls.filter(call=>call.path.endsWith('/summary'))).toHaveLength(priorSummaryCount+1);
 wire.failures.clear();await page.getByRole('button',{name:'Retry Cost workspace',exact:true}).click();await showCostSection(page,'Monthly cap');await expect(budget(page)).toBeVisible();
});
test('sdk/cost.detail — missing attributed totals show an error and a genuine zero result can be retried',async({context,page})=>{
 const {wire}=await connectCost(context,page);await showCostSection(page,'Monthly cap');await expect(edit(page)).toBeEnabled();wire.setTransform((path,value)=>path.endsWith('/user-breakdown')?{...(value as object),totals:{}}:value);
 await page.getByRole('tab',{name:'Breakdown',exact:true}).click();const open=page.getByRole('button',{name:'View usage for cost-user-1',exact:true});await open.click();const detail=page.getByRole('dialog',{name:'cost-user-1 usage details',exact:true});await expect(detail.getByRole('alert')).toContainText('User usage details unavailable.');await expect(detail).not.toContainText('0 requests · $0.00');
 wire.setTransform((path,value)=>{if(!path.endsWith('/user-breakdown'))return value;const raw=value as {totals:Record<string,unknown>};return {...raw,totals:{...raw.totals,cost_usd:0,cost_usd_exact:'0',requests:0,input_tokens:0,output_tokens:0,total_tokens:0},by_model:[]};});
 await detail.getByRole('button',{name:'Retry user details',exact:true}).click();await expect(detail).toContainText('0 requests · $0.00 in the selected range');expect(wire.calls.filter(call=>call.path.endsWith('/user-breakdown'))).toHaveLength(2);expect(wire.api.writes).toHaveLength(0);await page.keyboard.press('Escape');await expect(open).toBeFocused();
});
test('sdk/cost.user.preflight — a failed eligibility read keeps the draft retryable without a financial submission',async({context,page})=>{
 const {wire}=await connectCost(context,page);await showCostSection(page,'Monthly cap');await expect(edit(page)).toBeEnabled();await page.getByRole('tab',{name:'Budget',exact:true}).click();await openUser(page);await userField(page).fill('17.015');wire.failures.set('POST /api/v1/admin/budget/users/query',503);
 await userEditor(page).getByRole('button',{name:'Save user cap',exact:true}).click();await expect(userEditor(page).getByRole('alert')).toContainText('The update was not sent.');await expect(userField(page)).toHaveValue('17.015');await expect(userEditor(page).getByRole('button',{name:'Save user cap',exact:true})).toBeEnabled();await expect(userEditor(page).getByRole('button',{name:'Check saved user cap',exact:true})).toHaveCount(0);expect(wire.api.userWrites).toHaveLength(0);expect(wire.calls.filter(call=>call.path==='/api/v1/admin/budget/users'&&call.method==='PUT')).toHaveLength(0);
 wire.failures.clear();await userEditor(page).getByRole('button',{name:'Save user cap',exact:true}).click();await expect(userEditor(page)).toHaveCount(0);await expect(userMenuButton(page)).toBeFocused();expect(wire.api.userWrites).toHaveLength(1);expect(wire.api.users.get('cost-user-1')!.monthly_budget_usd).toBe(17.015);
});
test('sdk/cost.review — live Cost navigation mounts authoritative repository',async({context,page})=>{
 await connectCost(context,page,{path:'/configuration/agents'});
 await expect(page.getByRole('heading',{name:'Agents',exact:true, level: 1})).toBeVisible();
 await page.getByRole('link',{name:'Cost',exact:true}).click();
 await expect(page.getByRole('heading',{name:'Cost',exact:true, level: 1})).toBeVisible();
 await showCostSection(page,'Monthly cap');await expect(page.getByRole('region',{name:'Budget settings',exact:true})).toBeVisible();
});
