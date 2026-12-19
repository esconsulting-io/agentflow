import {showCostSection} from './cost-fixture';
import {expect,type Page} from '@playwright/test';
import {costReportingApi} from '../fixtures/cost-reporting-api';
import type {CostFixtureBase} from '../fixtures/cost-api';
export async function installLifecycle(page:Page,base:CostFixtureBase='XI'){
 const authorization={denied:new Set<string>(),calls:[]as URL[],beforeAuthorize:async(_url:URL)=>{}};
 const current=costReportingApi(base),other=costReportingApi(base),apis=new Map([['customer-success',current],['operations',other]]);
 const otherHost=other.records.host as typeof other.records.host&{target?:Record<string,unknown>|null};
 otherHost.target=otherHost.target?{...otherHost.target,subject_id:'other-cost-owner'}:null;
 if(otherHost.target)other.records.budget.primary_budget.subject.subject_id='other-cost-owner';
 other.records.budget.monthly_budget_usd=73;other.records.policy.monthlyBudgetUsd=73;
 await page.route('**/api/runtime-config', async route => {
  const response = await route.fetch({ maxRetries: 1 });
  const config = await response.json();
  await route.fulfill({ json: { ...config, mode: 'preview', agentflow: { ...config.agentflow, enabled: false } } });
 });
 await page.route('**/demo/cost/**',async route=>{const req=route.request(),url=new URL(req.url());if(url.pathname.endsWith('/authorizeContext')){authorization.calls.push(new URL(url));const allowed=!authorization.denied.has(url.searchParams.get('scopeId')??'');await authorization.beforeAuthorize(url);await route.fulfill({status:allowed?200:403,json:{allowed}}).catch(()=>{});return;}const api=apis.get(url.searchParams.get('scopeId')??'customer-success')??current,result=await api.fetch(url,req.method(),req.postData()?JSON.parse(req.postData()!):null);if('loseResponse'in result&&result.loseResponse){await route.abort('connectionreset').catch(()=>{});return;}await route.fulfill({status:result.status,json:result.json}).catch(()=>{});});
 return {current,other,apis,authorization};
}
export const capRegion=(page:Page)=>page.getByRole('region',{name:'Budget settings',exact:true});
export const capField=(page:Page)=>capRegion(page).getByRole('textbox',{name:'Monthly LLM budget cap in USD',exact:true});
export const capSave=(page:Page)=>capRegion(page).getByRole('button',{name:'Save cap',exact:true});
export async function editCap(page:Page){await showCostSection(page,'Monthly cap');await capRegion(page).getByRole('button',{name:'Edit cap',exact:true}).click();await expect(capField(page)).toBeVisible();}
export const scopeTrigger=(page:Page)=>page.getByRole('button',{name:/^Switch product and scope\. Current:/}).filter({visible:true});
export const picker=(page:Page)=>page.locator('[data-acorn-popover-content]:visible').filter({has:page.getByRole('heading',{name:'Switch product and scope',exact:true})});
export async function draftDepartment(page:Page,label:string){await scopeTrigger(page).click();await picker(page).getByRole('combobox',{name:'Department',exact:true}).click();await page.getByRole('option',{name:label,exact:true}).click();}
export async function switchDepartment(page:Page,label:string){await draftDepartment(page,label);await picker(page).getByRole('button',{name:'Apply context',exact:true}).click();await expect(scopeTrigger(page)).toHaveAccessibleName(new RegExp(label+'$'));await expect(page.getByRole('heading',{name:'Cost',exact:true, level: 1})).toBeVisible();}
export async function leaveCost(page:Page){await page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'Usage',exact:true}).click();await expect(page.getByRole('heading',{name:'Usage',exact:true, level: 1})).toBeVisible();}
export async function returnCost(page:Page){await page.getByRole('navigation',{name:'Area pages',exact:true}).getByRole('link',{name:'Cost',exact:true}).click();await expect(page.getByRole('heading',{name:'Cost',exact:true, level: 1})).toBeVisible();}
